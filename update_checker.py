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
      "installer_size": 123456789,
      "release_notes": "What's new in this release."
    }

When the person answers Yes, the installer is downloaded (with a progress
window), checked against installer_sha256, started silently, and AuraReader
closes and is started again by the installer. If installer_url or
installer_sha256 is missing, or the check fails for any reason, nothing is
run: the person is offered the download link in the browser instead.

To publish an update: run update_version_json.py (it fills in the version,
the link and the SHA-256 for you), publish the GitHub Release with
AuraReader-Setup.exe (from the Output folder) attached, and push version.json to the main
branch. Nothing about this module changes release to release.
"""

import ctypes
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from urllib.parse import urlparse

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


def _ssl_context() -> ssl.SSLContext:
    """Certificate trust for the app's own web connections.

    Python (OpenSSL) only knows the root certificates that are ALREADY in
    the Windows certificate store, while a browser fetches a missing one on
    demand. On a locked-down or rarely updated PC (office computers, groups
    with root-certificate updates switched off) that made the download fail
    with "CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate"
    even though the same link opens fine in a browser. So trust BOTH the
    Windows store (this also keeps company inspection certificates working)
    and the certifi list of public roots shipped with the app."""
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return context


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
    with urllib.request.urlopen(
        request, timeout=_REQUEST_TIMEOUT_SECONDS, context=_ssl_context()
    ) as resp:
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
        else:
            _clear_marker()                  # nothing pending: any earlier install finished
            if not silent:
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


def _sha256_of_file(path: str) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _download_with_python(url: str, dest: str, on_progress, cancel_event) -> str:
    """Download with Python's own web code. Returns the SHA-256 of what was
    saved. Raises _Cancelled if cancel_event is set."""
    request = urllib.request.Request(url, headers={"User-Agent": "AuraReader-Updater"})
    part = dest + ".part"
    sha = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=30, context=_ssl_context()) as resp:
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


def _download_with_windows(url: str, dest: str, on_progress, cancel_event,
                           expected_size: int = 0) -> str:
    """Second way to download, used when the first fails (typically a
    certificate problem): ask Windows itself - PowerShell, or curl.exe which
    comes with Windows 10/11. They use the same certificate handling as the
    browser (missing certificates are fetched automatically, company proxies
    and their certificates just work). Safe because the caller still checks
    the file's SHA-256 against version.json before anything is run."""
    if not _is_trusted_https(url) or "'" in url or '"' in url:
        raise RuntimeError("The download address is not trusted.")
    part = dest + ".part"
    ps_part = part.replace("'", "''")
    script = (
        "$ProgressPreference='SilentlyContinue'; "
        "try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}; "
        f"Invoke-WebRequest -UseBasicParsing -Uri '{url}' -OutFile '{ps_part}'"
    )
    commands = [["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", script]]
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if curl:
        commands.append([curl, "-L", "--fail", "--silent", "--show-error",
                         "--ssl-no-revoke", "-o", part, url])
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    last_error = "no Windows download tool could be started"
    for command in commands:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        try:
            proc = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, creationflags=no_window)
        except OSError as ex:
            last_error = str(ex)
            continue
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                raise _Cancelled()
            try:
                size = os.path.getsize(part)
            except OSError:
                size = 0
            on_progress(size, expected_size)
            time.sleep(0.3)
        _out, err = proc.communicate()
        if proc.returncode == 0 and os.path.isfile(part) and os.path.getsize(part) > 0:
            break
        last_error = ((err or b"").decode("utf-8", "replace").strip()[:200]
                      or f"exit code {proc.returncode}")
    else:
        raise RuntimeError(last_error)
    digest = _sha256_of_file(part)
    if os.path.exists(dest):
        os.remove(dest)
    os.replace(part, dest)
    return digest


def _download_installer(url: str, dest: str, on_progress, cancel_event,
                        expected_size: int = 0) -> str:
    """Blocking download (run from a worker thread). Tries Python's own
    connection first and, if that fails for any reason, Windows' own download
    tools. Returns the SHA-256 of what was saved. Raises _Cancelled if
    cancel_event is set."""
    try:
        return _download_with_python(url, dest, on_progress, cancel_event)
    except _Cancelled:
        raise
    except Exception as first_error:
        try:
            os.remove(dest + ".part")
        except OSError:
            pass
        try:
            return _download_with_windows(url, dest, on_progress, cancel_event, expected_size)
        except _Cancelled:
            raise
        except Exception as second_error:
            raise RuntimeError(f"{first_error} / second try: {second_error}")


def _offer_browser_download(parent, download_url: str, reason: str):
    """Fallback: show why the automatic update did not happen and open the
    download link in the browser, so the person can still update."""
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


def _start_auto_update(parent, info: dict, visible: bool = False):
    """Yes was pressed: download the installer with a progress window, check
    it, run it silently, and let it restart AuraReader."""
    version = str(info.get("latest_version", "")).strip()
    url = info["installer_url"].strip()
    expected = info["installer_sha256"].strip().lower()
    fallback_url = (info.get("download_url") or url).strip()
    try:
        expected_size = int(info.get("installer_size") or 0)   # optional; only for a progress percentage
    except (TypeError, ValueError):
        expected_size = 0

    folder = _update_folder()
    safe_version = re.sub(r"[^0-9A-Za-z.\-]", "_", version) or "new"
    dest = os.path.join(folder, f"AuraReader-Setup-{safe_version}.exe")

    # Already downloaded and still matching the checksum (for instance the
    # last install attempt did not finish): no need to download it again.
    if os.path.isfile(dest):
        try:
            if _sha256_of_file(dest) == expected:
                _run_installer_and_exit(parent, dest, fallback_url, version, visible)
                return
        except OSError:
            pass

    cancel_event = threading.Event()
    dialog = wx.ProgressDialog(
        "Downloading AuraReader Update",
        f"Downloading AuraReader version {version}. Please wait.",
        maximum=100, parent=parent,
        style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_ELAPSED_TIME | wx.PD_AUTO_HIDE,
    )
    state = {"bucket": -1, "closed": False}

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
                    parent.announce(f"Downloading update, {percent} percent.")
                except Exception:
                    pass
        else:
            keep_going, _skip = dialog.Pulse("Downloading AuraReader update.")
        if not keep_going:
            cancel_event.set()

    def on_done_ui(error, digest, cancelled):
        state["closed"] = True
        try:
            dialog.Destroy()
        except Exception:
            pass
        if cancelled:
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
        _run_installer_and_exit(parent, dest, fallback_url, version, visible)

    def worker():
        try:
            digest = _download_installer(
                url, dest,
                lambda done, total: wx.CallAfter(on_progress_ui, done, total),
                cancel_event, expected_size)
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


def _update_folder() -> str:
    folder = os.path.join(tempfile.gettempdir(), "AuraReader-update")
    os.makedirs(folder, exist_ok=True)
    return folder


def _marker_path() -> str:
    return os.path.join(_update_folder(), "pending.json")


def _write_marker(version: str, installer: str, log: str):
    """Remembers that an install was started. If the new version is running
    next time this is simply deleted; if the OLD version is still running,
    the install did not finish and the person is offered a visible retry."""
    try:
        with open(_marker_path(), "w", encoding="utf-8") as f:
            json.dump({"version": version, "installer": installer, "log": log,
                       "started": time.time()}, f)
    except OSError:
        pass


def _read_marker():
    try:
        with open(_marker_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _clear_marker():
    try:
        os.remove(_marker_path())
    except OSError:
        pass


def _log_problem_lines(log_path: str, limit: int = 3) -> list:
    """A few error-looking lines from the installer's own log, for the
    retry message (the log can also contain harmless notes)."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception:
        return []
    words = ("error", "exception", "failed", "unable", "cannot", "could not")
    hits = [ln.strip()[:160] for ln in lines if any(w in ln.lower() for w in words)]
    return hits[-limit:]


def _run_installer_and_exit(parent, installer_path: str, fallback_url: str,
                            version: str = "", visible: bool = False):
    """Starts the checked installer silently (Windows shows its normal
    administrator permission prompt, because the program is installed in
    Program Files) and closes AuraReader so the files can be replaced. The
    installer starts the new version again when it has finished."""
    safe_version = re.sub(r"[^0-9A-Za-z.\-]", "_", str(version)) or "new"
    log_path = os.path.join(_update_folder(), f"install-{safe_version}.log")
    # Message boxes are NOT suppressed any more: if the installer hits a
    # problem the person sees it instead of the update silently not
    # happening. visible=True (the retry) also shows the normal wizard.
    params = (f'/NORESTART /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /RELAUNCH=1 '
              f'/LOG="{log_path}"')
    if not visible:
        params = "/SILENT " + params
    _write_marker(str(version), installer_path, log_path)
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "open", installer_path, params, os.path.dirname(installer_path), 1)
    except Exception:
        result = 0
    if result <= 32:
        _clear_marker()
        wx.MessageBox(
            "The update was downloaded but the installer did not start. If you cancelled "
            "the Windows permission prompt, you can try again from Menu, Help, Check for "
            "Updates.",
            "Update Not Started", wx.OK | wx.ICON_WARNING, parent)
        return
    try:
        parent.announce(
            "Installing the update. AuraReader will close and open again by itself. "
            "This can take a minute, please wait.")
    except Exception:
        pass
    wx.CallLater(1500, parent.Close)
    # If the window closes but the program stays alive in the background
    # (a leftover thread), the installer cannot replace its files and the
    # update silently fails. Make sure the process really ends.
    backstop = threading.Timer(8.0, lambda: os._exit(0))
    backstop.daemon = True
    backstop.start()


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

    marker = _read_marker() if auto else None
    retry = bool(marker and str(marker.get("version")) == str(latest_version))

    message = f"AuraReader version {latest_version} is available."
    if retry:
        message += ("\n\nThe last automatic install did not finish. This time the installer "
                    "will open on screen so you can follow each step.")
        problems = _log_problem_lines(str(marker.get("log") or ""))
        if problems:
            message += "\n\nFrom the installer log:\n" + "\n".join(problems)
    elif release_notes:
        message += f"\n\nWhat's new:\n{release_notes}"
    if auto:
        message += ("\n\nWould you like to install it now? AuraReader will close, update "
                    "itself and open again. Please save your work first." if retry else
                    "\n\nWould you like to download and install it now? AuraReader will "
                    "close, update itself and start again. Please save your work first.")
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
        try:
            _start_auto_update(parent, info, visible=retry)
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
