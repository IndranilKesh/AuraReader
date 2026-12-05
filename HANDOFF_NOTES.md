# AuraReader - handoff notes (read this first)

## What it is
AuraReader is an accessible OCR PDF reader for **Windows + NVDA**, built by Indranil Kesh, who is **blind**
and tests by ear (sighted colleagues check visuals). Python + wxPython; the reading pane is an embedded
Edge **WebView2** browser, so NVDA browse mode works on the page. Current version: **1.0.3** (published via
GitHub; `update_checker.py` reads `version.json` from the repo's main branch).

Two ways to read a document:
- **Online**: Gemini (`gemini_ocr.py`), best accuracy.
- **Offline**: Tesseract (local) or **Open without OCR** (reads a typed PDF's own text).
A "Reading method" combo box (next to the page range) chooses: OCR with Gemini / OCR with Tesseract / Open without OCR.

## File map
| File | Role |
|---|---|
| `gui.py` | Whole UI, menus, key handling, OCR worker threads, save/export flow, page HTML/JS. Largest file. |
| `pdf_processor.py` | `PDFDocument` / `ImageDocument`: native text extraction, local Tesseract OCR, typed-vs-scanned detection, damaged-text detection and repair, accurate-OCR-data download. |
| `image_refine.py` | Image clean-up. `refine_image_file` (pre-OCR "Refine Images") and the **Original PDF** pipeline `prepare_original_page(s)` (page finder with 4-corner perspective flattening, lighting/grain/sharpen, orientation, quality report). Pure numpy/Pillow (scipy was removed). |
| `export_formats.py`, `saved_documents.py` | HTML/PDF/Word/TXT export; `to_image_pdf` builds the Original PDF; saved-document reopen. |
| `config_manager.py` | JSON settings in `%APPDATA%\AccessiblePDFReader`. |
| `update_checker.py`, `version.json` | Startup update check (silent when up to date/offline). |
| `integrity.py`, `generate_integrity_manifest.py` | SHA-256 manifest for help/license/audio. **Re-run the generator after editing `help.html`, `license.html` or any `audio-*.wav`, before building.** |
| `main.spec`, `AuraReader.iss`, `version_info.txt` | PyInstaller + Inno Setup build. Version string lives in `gui.py` (`APP_VERSION`), `.iss`, `version_info.txt`, `version.json`, `help.html`. |

**Not in this zip (the user has them):** `nvda_speech.py`, `audio_announcer.py`, `audio-*.wav` voice clips,
`nvdaControllerClient.dll`, `tesseract-bundle/`. Ask for them only if a change touches them.

## Build
`pip install -r requirements.txt` then `pyinstaller main.spec --noconfirm --clean`; compile `AuraReader.iss`
in Inno Setup from the project folder (reads `dist\main`, writes `Output\`). For the installer, put the
**accurate** `ben.traineddata` (tessdata_best) in `tesseract-bundle\tessdata`.

## What was built/fixed in this series (all delivered and tested)
- **Open without OCR**: native extraction rebuilt (paragraphs, real headings/lists, tables with `<th scope=col>`, ligatures, hyphen join); per-page verdict: text / picture / blank / scrambled.
- **Bengali/Indic repair**: Word's PDF export puts fake spaces inside words (`ইউর োপ`); removed by space *width* + post-base marks. Detector judges letter runs, so bilingual text isn't flagged.
- **Damaged text layer** (e.g. ePub-to-PDF with junk glyph codes): that page is read with **local OCR** in the page's own script; summary says how many pages.
- **Accurate OCR data**: Preference > *Download Accurate OCR Data...* fetches tessdata_best into `%APPDATA%\...\tessdata`; quick ("fast") Indic models are detected by file size and the user is told once. Fast vs best changed "ট্রেন" from `টন` to correct.
- **Original PDF vs OCRed PDF** (image documents only, Save > PDF): choice list, background export with spoken progress, spoken per-page quality report. Page finder uses the sheet outline -> 4 corners -> perspective flatten.
- **Fixed bugs worth knowing**: `deskew` rotated the wrong way (doubled tilt) - now `rotate(+angle)`; JPEG `optimize=True` crashed on grainy photos; scipy dependency removed; Ctrl+W/S flows wrapped in `_guarded` (errors -> message box + `error.log`); native mode shows a neutral loading page first (NVDA read the first heading badly otherwise); WebView2 software rendering (`--disable-gpu` env var in `main.py`) + repaint nudge + visibility self-check.

## Rules/gotchas for further work
- **Threading**: the page script talks to Python via `navcmd:` URLs inside WebView2's veto callback - always defer with `wx.CallAfter` (re-entrancy broke Ctrl+PageUp/Down once). Never run slow work on the GUI thread.
- NVDA behaviour can't be tested here. Say what was tested and what wasn't.
- Windows-only code (`wx`, WebView2, ctypes.windll) cannot run on Linux; `dev_tests/harness.py` stubs `wx` so GUI *logic* can be driven headlessly. Test scripts hard-code `/tmp/tess` and `/home/claude/work`; adjust paths. `mk*.py` regenerate the synthetic fixtures; Tesseract `ben` data (best and fast) is needed for the Bengali tests.
- `ImageDocument` borrows `PDFDocument.extract_page_html_local_ocr`; helpers that method uses must be module-level functions.
- User style: short, plain-English on-screen messages (round brackets `( )` for page notices, not square), one change at a time, don't alter things not asked. Always rebuild file sync: gui/pdf_processor/image_refine/config_manager/export_formats/saved_documents/main must be updated **together** (a mismatched set caused a real crash).

## Open items / ideas (not done)
1. **Original PDF for scanned PDFs** (currently only image documents get the OCRed/Original choice; it is gated by `isinstance(self.pdf, ImageDocument)` in `on_export_document` and `_maybe_save_before_closing`). Designed and prototyped, then paused at the user's request: treat a page as a scan when images cover >=85% of it (`page.get_image_info()`), render at 300 dpi and clean it with `prepare_original_page`, **copy typed/vector pages through unchanged**, build a snapshot sub-PDF of the exported pages before starting the background thread.
2. Unanswered: keep Open Document / page-range controls visible after opening, for sighted viewers? (They are hidden on purpose; reachable via Menu / Ctrl+O.)
3. Damaged ePub-PDFs: could learn glyph->conjunct maps (embedded subset fonts have no GSUB/glyph names) instead of OCR; or offer Gemini for those pages.
4. Re-run `generate_integrity_manifest.py` now - `help.html` changed several times since the last manifest.

## Release checklist (added with the maximise fix / What's New)
- **Maximise/restore fix**: `MainFrame._on_frame_resized` -> `_repaint_after_resize` (debounced, two passes, then `_check_page_visible`). Untested on real Windows - check it there.
- **What's New**: Menu > Help > What's New (`WhatsNewDialog`, text in `WHATS_NEW_TEXT` in `gui.py`). Rewrite that text for every release.
- **Publishing an update**: build installer -> new GitHub Release with it attached -> edit `version.json` on `main` (`latest_version`, `release_notes`). Installed copies older than that version show the update popup at startup.
- Keep the version in step in: `gui.py` `APP_VERSION`, `AuraReader.iss`, `version_info.txt`, `version.json`, `help.html`.

## Shortcut keys after a document opens (1.0.1)
- `_DocumentKeyHook` in `gui.py`: a Windows low-level keyboard hook that catches the app's own shortcuts while the document view is showing, because WebView2 keeps keys to itself. It only acts when this app's window is active and the keyboard is not in a text/combo box. Install result and the first handled keys are written to `error.log` ("system-level shortcut keys: ...").
- Low-level keyboard hooks can make some antivirus programs suspicious. If that becomes a problem, remove the two lines that create/install `_key_hook` in `MainFrame.__init__`.

## Announcements that answer a shortcut interrupt NVDA (1.0.1)
- NVDA's controller only queues speech. `_nvda_cancel_speech()` (gui.py) calls `nvdaController_cancelSpeech` from the bundled `nvdaControllerClient.dll`; `announce()` uses it for ~1.5 s after `_mark_user_command()` (called from `_DocumentKeyHook`, the `navcmd:` handler and `on_char_hook`). Background announcements (OCR progress, "Please wait") never interrupt. `nvda_speech.py` was not available when this was written - if it already has a cancel function (`cancel_speech` / `cancel`) that one is used first.

## Automatic update (1.0.1)
- `update_checker.py`: Yes in the update dialog downloads `installer_url` (GitHub only, https), checks it against `installer_sha256` from `version.json`, runs it with `/SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1` via ShellExecute (UAC prompt), then closes the app. `AuraReader.iss` has a `[Run]` entry with `Check: ShouldRelaunch` that restarts the new version. Without the two fields (or when not running as the built exe) it falls back to opening `download_url` in the browser.
- The installer file is now `Output\AuraReader-Setup.exe` (no space) so `releases/latest/download/AuraReader-Setup.exe` always works.
- Release order: build installer -> `python update_version_json.py "notes"` (fills version, links, SHA-256) -> push -> `gh release create ... "Output\AuraReader-Setup.exe"`.
- Copies built before this version only open the link in the browser; auto-install starts working from this version onward.

## Silent update and the license page
- `NextButtonClick` in `AuraReader.iss` returns True when `WizardSilent`, otherwise the updater's silent install stopped at "You must accept the agreement" (the custom license page's radio button can never be ticked in a silent run).
