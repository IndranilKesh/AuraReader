"""
nvda_speech.py
----------------
Speaks messages directly through NVDA using the official
nvdaControllerClient DLL when available (the standard technique used by
accessible Windows apps to push announcements to NVDA regardless of
focus). If the DLL isn't present, callers should fall back to a
focus-based announcement (see gui.py's `announce()` helper), which
NVDA will read automatically because it is a genuine UI focus change.

To enable direct NVDA speech:
1. Download the "NVDA Controller Client" from the NVDA add-on/dev
   resources (part of the NVDA SDK, distributed by NV Access).
2. Copy `nvdaControllerClient64.dll` (64-bit Python) or
   `nvdaControllerClient32.dll` (32-bit Python) into this folder,
   renamed to `nvdaControllerClient.dll`.
3. Restart the app. Direct speech will be used automatically.

This is entirely optional - the app remains fully usable without it.
"""

import ctypes
import os

_dll = None
_load_attempted = False


def _load_dll():
    global _dll, _load_attempted
    if _load_attempted:
        return _dll
    _load_attempted = True
    dll_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nvdaControllerClient.dll")
    if os.path.exists(dll_path):
        try:
            _dll = ctypes.windll.LoadLibrary(dll_path)
        except OSError:
            _dll = None
    return _dll


def is_available() -> bool:
    return _load_dll() is not None


def speak(message: str) -> bool:
    """
    Speak a message directly through NVDA.
    Returns True if the message was sent via the NVDA controller client,
    False if the DLL isn't available (caller should use a fallback).
    """
    dll = _load_dll()
    if dll is None:
        return False
    try:
        dll.nvdaController_speakText(message)
        return True
    except Exception:
        return False


def cancel_speech() -> None:
    dll = _load_dll()
    if dll is not None:
        try:
            dll.nvdaController_cancelSpeech()
        except Exception:
            pass
