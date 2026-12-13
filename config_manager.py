"""
config_manager.py
------------------
Handles first-run setup and persistent local storage of the user's
Gemini API key. No server involved - everything is stored in a local
JSON file under the user's AppData folder.
"""

import json
import os

APP_DIR_NAME = "AccessiblePDFReader"


def get_config_dir() -> str:
    """Return (and create if necessary) the app's config folder in AppData."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    config_dir = os.path.join(base, APP_DIR_NAME)
    os.makedirs(config_dir, exist_ok=True)
    return config_dir


def get_config_path() -> str:
    return os.path.join(get_config_dir(), "config.json")


def load_config() -> dict:
    path = get_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_config(data: dict) -> None:
    path = get_config_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_api_key() -> str:
    return load_config().get("gemini_api_key", "").strip()


def set_api_key(api_key: str) -> None:
    cfg = load_config()
    cfg["gemini_api_key"] = api_key.strip()
    save_config(cfg)


def get_model_name() -> str:
    return load_config().get("gemini_model", "gemini-flash-lite-latest")


def set_model_name(model_name: str) -> None:
    cfg = load_config()
    cfg["gemini_model"] = model_name.strip()
    save_config(cfg)


def get_batch_size() -> int:
    """How many PDF pages are sent to Gemini in a single API call.
    Higher = fewer requests used against your free daily quota, at the
    cost of a slightly longer wait before that group of pages appears.
    3 is a safe default that balances speed and quota savings."""
    try:
        return max(1, int(load_config().get("ocr_batch_size", 3)))
    except (TypeError, ValueError):
        return 3


def set_batch_size(size: int) -> None:
    cfg = load_config()
    cfg["ocr_batch_size"] = max(1, int(size))
    save_config(cfg)


def get_save_folder() -> str:
    """User-chosen folder for saving/exporting OCR'd documents (HTML,
    PDF, or TXT - see saved_documents.py). Empty string means "not set
    yet" - callers should fall back to the default
    %APPDATA%\\AccessiblePDFReader\\Saved Documents folder in that case."""
    return load_config().get("save_folder", "").strip()


def set_save_folder(path: str) -> None:
    cfg = load_config()
    cfg["save_folder"] = (path or "").strip()
    save_config(cfg)


def get_save_folder_prompt_shown() -> bool:
    """Whether the user has already been asked - the first time they
    reached any part of the save/export system - whether they'd like
    to choose their own folder for OCR'd documents (HTML, PDF, and
    Plain Text). True whether they said yes, said no, or picked a
    folder that turned out unusable - either way, they've been asked
    once and it should never happen automatically again (they can
    still change it any time via the File menu's "Choose Save
    Folder..." item)."""
    return bool(load_config().get("save_folder_prompt_shown", False))


def set_save_folder_prompt_shown(shown: bool = True) -> None:
    cfg = load_config()
    cfg["save_folder_prompt_shown"] = bool(shown)
    save_config(cfg)


def get_offline_dialog_skip() -> bool:
    """Whether the user checked "Don't show this message again" on the
    Offline Mode confirmation dialog (see gui.py's OfflineModeDialog,
    shown each time a document is opened). When True, future document
    opens skip the dialog entirely and silently reuse
    get_offline_dialog_choice() instead."""
    return bool(load_config().get("offline_dialog_skip", False))


def set_offline_dialog_skip(skip: bool) -> None:
    cfg = load_config()
    cfg["offline_dialog_skip"] = bool(skip)
    save_config(cfg)


def get_offline_dialog_choice() -> bool:
    """The user's last answer to the Offline Mode confirmation dialog
    (True = open offline, False = open online/normal OCR). Only
    actually used automatically when get_offline_dialog_skip() is
    True; otherwise the dialog is shown fresh every time and this is
    just what pre-selects nothing in particular - the dialog always
    asks."""
    return bool(load_config().get("offline_dialog_choice", False))


def set_offline_dialog_choice(offline: bool) -> None:
    cfg = load_config()
    cfg["offline_dialog_choice"] = bool(offline)
    save_config(cfg)


def get_ocr_language() -> str:
    """Tesseract language code(s) used for local OCR of scanned pages
    in Offline Mode (see pdf_processor.extract_page_html_local_ocr) -
    e.g. "eng", "ben", or "ben+eng" to try both. Defaults to English,
    same as Tesseract's own default - getting this wrong for a
    non-English document is the most common cause of garbled-looking
    Offline Mode OCR results (see gui.py's "Set Offline OCR
    Language..." menu item)."""
    return load_config().get("ocr_language", "eng").strip() or "eng"


def set_ocr_language(lang: str) -> None:
    cfg = load_config()
    cfg["ocr_language"] = (lang or "eng").strip() or "eng"
    save_config(cfg)


def get_offline_force_ocr() -> bool:
    """Whether Offline Mode should skip a PDF's own embedded text
    layer entirely and always run local OCR instead (see gui.py's
    "Force OCR in Offline Mode" checkable menu item and
    PDFDocument.extract_page_html_local_ocr). Off by default, since
    the embedded text layer is normally both more accurate AND much
    faster than OCR when it's usable.

    Exists for PDFs whose embedded text is technically present but
    encoded in a broken/non-standard character order by whatever tool
    produced the file (a real, not-uncommon issue with some Bengali
    and other non-Latin-script PDF generators) - Offline Mode has no
    reliable way to detect that automatically, since the text LOOKS
    present and non-empty, it's just wrong. Turning this on forces
    every page through OCR (reading the actual rendered glyphs
    instead), which sidesteps a broken text layer entirely at the
    cost of being slower and only as accurate as local OCR itself
    manages."""
    return bool(load_config().get("offline_force_ocr", False))


def set_offline_force_ocr(force: bool) -> None:
    cfg = load_config()
    cfg["offline_force_ocr"] = bool(force)
    save_config(cfg)


def get_tesseract_path() -> str:
    """Optional explicit path to tesseract.exe, for the rare case where
    Tesseract OCR (used for scanned-page support in Offline Mode - see
    pdf_processor.configure_tesseract) is installed somewhere other
    than PATH or the common default install locations pdf_processor
    already checks automatically. Empty string means "not set" -
    pdf_processor falls back to its own automatic detection in that
    case."""
    return load_config().get("tesseract_path", "").strip()


def set_tesseract_path(path: str) -> None:
    cfg = load_config()
    cfg["tesseract_path"] = (path or "").strip()
    save_config(cfg)


DISPLAY_MODES = ("beep", "voice", "text")
DEFAULT_DISPLAY_MODE = "beep"


def get_display_mode() -> str:
    """Governs ALL automatic feedback for the "waiting on the first
    page" period at the start of OCR (see gui.py's start_ocr) - both
    what's spoken/played AND what's shown on screen, controlled
    together by the "Progress Report" combo box next to the Open
    Document button:

    - "beep" (the default, new in 1.2): a soft beep repeats every
      couple of seconds (see beep_player.py) until the first page
      appears. NVDA stays silent during the wait, so nothing talks over
      the beeps; on screen, just a progress bar and the bare percentage,
      as in "voice". The user can still press F7 at any time to hear
      the percentage.
    - "voice": the recorded audio clips play automatically ("OCR in
      Progress" once, then "Please wait" repeated - see
      audio_announcer.play_once_then_repeat); NVDA does NOT speak
      "OCR in Progress" or "Please wait" itself (that would talk over
      the clips), but IS given a separate, short announcement of just
      the bare percentage ("45 percent") as it updates, so NVDA users
      still get live progress rather than total silence between clips;
      on screen, neither phrase appears either - just a visual
      progress bar and the same bare percentage number (see gui.py's
      _set_progress_display / _build_waiting_page_html).
    - "text": no recorded audio plays; NVDA speaks "OCR in Progress,
      N percent" once and then "Please wait" every few seconds (see
      gui.py's _please_wait_timer); on screen, that same text is shown.

    Defaults to "beep" when the user has never chosen a mode. Someone who
    already chose "voice" or "text" in an earlier version keeps that
    choice (the setting is only ever written when the user picks one).
    Only ever affects that BEFORE-first-page period; background OCR
    status shown after the first page is already displayed always stays
    plain text/NVDA speech regardless of this setting, and the manual
    Ctrl+P / F7 check-in shortcuts always work regardless of it too."""
    mode = load_config().get("display_mode", DEFAULT_DISPLAY_MODE)
    return mode if mode in DISPLAY_MODES else DEFAULT_DISPLAY_MODE


def set_display_mode(mode: str) -> None:
    cfg = load_config()
    cfg["display_mode"] = mode if mode in DISPLAY_MODES else DEFAULT_DISPLAY_MODE
    save_config(cfg)



def get_default_export_format() -> str:
    """Last format the user picked in the Save/Export dialog ('html',
    'pdf', or 'txt'), remembered as the default pre-selected choice
    next time so repeat exports don't require re-selecting it."""
    return load_config().get("default_export_format", "html")


def set_default_export_format(fmt: str) -> None:
    cfg = load_config()
    cfg["default_export_format"] = (fmt or "html").strip()
    save_config(cfg)


def get_auto_check_updates() -> bool:
    """Whether AuraReader should silently check GitHub for a newer
    version shortly after startup and, if one is found, automatically
    show the "Update Available" dialog (see update_checker.py and
    gui.py's MainFrame.__init__) - the checkbox in the Menu labelled
    "Automatically Check for Updates on Startup". Defaults to True:
    the app checks on startup unless the user has explicitly turned
    this off. Either way, "Check for Updates..." remains available as
    a manual, on-demand menu item regardless of this setting."""
    return bool(load_config().get("auto_check_updates", True))


def set_auto_check_updates(enabled: bool) -> None:
    cfg = load_config()
    cfg["auto_check_updates"] = bool(enabled)
    save_config(cfg)


OCR_METHODS = ("gemini", "tesseract", "native")


def get_ocr_method() -> str:
    """The OCR engine the person last chose explicitly in the "Reading
    method" combo box next to the page range: "gemini" (OCR with
    Gemini) or "tesseract" (OCR with Tesseract). Defaults to "gemini".

    "native" (Open without OCR) is deliberately NEVER the remembered
    value - gui.py detects typed versus scanned on its own every time a
    document is opened and pre-selects "Open without OCR" for typed
    ones, so remembering it here would wrongly carry it over to the
    next scanned document. This setting only decides which OCR engine
    is pre-selected when a document does need OCR."""
    method = load_config().get("ocr_method", "gemini")
    return method if method in ("gemini", "tesseract") else "gemini"


def set_ocr_method(method: str) -> None:
    if method not in ("gemini", "tesseract"):
        return  # "native" is per-document, never remembered - see get_ocr_method
    cfg = load_config()
    cfg["ocr_method"] = method
    save_config(cfg)


def get_pdf_export_type() -> str:
    """Last choice in the "Choose PDF Type" dialog shown when saving an
    image document as PDF: "ocr" (OCRed PDF) or "original" (Original
    PDF). Pre-selected next time; defaults to "ocr"."""
    value = load_config().get("pdf_export_type", "ocr")
    return value if value in ("ocr", "original") else "ocr"


def set_pdf_export_type(value: str) -> None:
    if value not in ("ocr", "original"):
        return
    cfg = load_config()
    cfg["pdf_export_type"] = value
    save_config(cfg)
