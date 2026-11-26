# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = []
tmp_ret = collect_all('wx')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# reportlab (used for the accessible PDF export - see export_formats.py)
# ships its own font-metrics/encoding data files that must be bundled
# alongside the code, or PDF export will fail at runtime in the built
# .exe even though it works fine running from source.
tmp_ret = collect_all('reportlab')
if not tmp_ret[0] and not tmp_ret[1] and not tmp_ret[2]:
    # collect_all() finds nothing and fails SILENTLY (no build error) if
    # reportlab isn't installed in the exact Python environment you're
    # running PyInstaller from - it does not check requirements.txt for
    # you. Building anyway would produce a .exe that looks fine but
    # throws "ModuleNotFoundError: No module named 'reportlab'" for
    # every single user the first time they try to export a PDF, since
    # the module simply isn't in the bundle. Fail the build here
    # instead, with a message that says exactly what to do, rather than
    # letting that reach an end user first.
    raise SystemExit(
        "\n\nBUILD ABORTED: reportlab is not installed in this Python "
        "environment, so PyInstaller cannot bundle it - the built .exe "
        "would fail with \"ModuleNotFoundError: No module named "
        "'reportlab'\" the first time anyone tries to export a PDF.\n\n"
        "Fix: run\n\n    pip install -r requirements.txt\n\n"
        "in this SAME environment/venv you're building with, then run "
        "PyInstaller again.\n"
    )
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# python-docx (used for the Word/.docx export - see export_formats.py's
# to_docx). Treated as a hard build requirement, same as reportlab
# just above and for the exact same reason: unlike pytesseract/Pillow
# (which the app already degrades gracefully without), "Word Document
# (.docx)" is always offered as a save/export choice in the Save/
# Export dialog - a build missing this module would let someone pick
# that option and then hit "ModuleNotFoundError: No module named
# 'docx'" instead of a working export.
tmp_ret = collect_all('docx')
if not tmp_ret[0] and not tmp_ret[1] and not tmp_ret[2]:
    raise SystemExit(
        "\n\nBUILD ABORTED: python-docx is not installed in this Python "
        "environment, so PyInstaller cannot bundle it - the built .exe "
        "would fail with \"ModuleNotFoundError: No module named 'docx'\" "
        "the first time anyone tries to export to Word.\n\n"
        "Fix: run\n\n    pip install -r requirements.txt\n\n"
        "in this SAME environment/venv you're building with, then run "
        "PyInstaller again.\n"
    )
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# Pillow/PIL is now a HARD build requirement, unlike pytesseract just
# below: pdf_processor.py imports `from PIL import Image` at module
# level, unconditionally (not inside the optional pytesseract
# try/except), because ImageDocument needs it for basic image-file
# (JPG/PNG/etc.) support in BOTH Online and Offline Mode, not only for
# local OCR - so the app itself now fails to even start without it,
# not just "loses one feature" the way it does without pytesseract.
tmp_ret = collect_all('PIL')
if not tmp_ret[0] and not tmp_ret[1] and not tmp_ret[2]:
    raise SystemExit(
        "\n\nBUILD ABORTED: Pillow is not installed in this Python "
        "environment, so PyInstaller cannot bundle it - the built .exe "
        "would fail to start at all with \"ModuleNotFoundError: No "
        "module named 'PIL'\".\n\n"
        "Fix: run\n\n    pip install -r requirements.txt\n\n"
        "in this SAME environment/venv you're building with, then run "
        "PyInstaller again.\n"
    )
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# numpy - used by image_refine.py (auto-crop/deskew/orientation for
# the "Refine Images" feature). Also a hard build requirement, same
# as Pillow just above and for the same underlying reason: an
# image-sourced document's range_panel always offers the Refine
# Images button/menu item/F5 shortcut regardless of whether numpy is
# actually installed, so a build missing it would let someone press
# that and hit "ModuleNotFoundError: No module named 'numpy'" instead
# of a working refine.
tmp_ret = collect_all('numpy')
if not tmp_ret[0] and not tmp_ret[1] and not tmp_ret[2]:
    raise SystemExit(
        "\n\nBUILD ABORTED: numpy is not installed in this Python "
        "environment, so PyInstaller cannot bundle it - the built .exe "
        "would fail with \"ModuleNotFoundError: No module named "
        "'numpy'\" the first time anyone presses Refine Images.\n\n"
        "Fix: run\n\n    pip install -r requirements.txt\n\n"
        "in this SAME environment/venv you're building with, then run "
        "PyInstaller again.\n"
    )
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# pytesseract (used for local, fully offline OCR of scanned
# pages when the user has Tesseract OCR installed - see
# pdf_processor.py's extract_page_html_local_ocr). Unlike Pillow just
# above, this genuinely is still optional at runtime - the app
# degrades gracefully if Tesseract itself isn't installed on the end
# user's machine (see is_local_ocr_available) - so a missing
# pytesseract here is NOT a fatal build error; it just means local OCR
# won't be offered at all in the built .exe, same as running from
# source without it installed.
tmp_ret = collect_all('pytesseract')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

# Note: pytesseract is only a thin Python wrapper - it does NOT bundle
# the actual Tesseract OCR program itself, which is a separate native
# Windows install (see README / pdf_processor.configure_tesseract).
# End users who want scanned-page support in Offline Mode still need
# to install Tesseract OCR separately; this .exe just needs to be able
# to find it, which configure_tesseract already handles automatically
# for the common default install locations.

# Bundle the optional NVDA controller DLL automatically if it's sitting
# next to this spec file, so it's never accidentally left out of a build -
# it just won't be there (and the app falls back to status-bar-only
# announcements, same as if this block found nothing) if you haven't
# downloaded it yet. See nvda_speech.py for what this enables.
_nvda_dll = os.path.join(os.path.dirname(os.path.abspath(SPEC)), "nvdaControllerClient.dll")
if os.path.exists(_nvda_dll):
    binaries += [(_nvda_dll, ".")]

# Bundle any recorded audio clips automatically (see audio_announcer.py -
# these are flat files named "audio-<event>.wav" sitting next to this
# spec file, not inside a subfolder). Same reasoning as the NVDA DLL
# above: whichever of these actually exist get included; any you
# haven't recorded yet are simply absent from the build, same as
# running from source without them - audio_announcer.py already
# degrades gracefully (falls back to spoken NVDA announcements) when a
# clip is missing.
import glob
for _wav in glob.glob(os.path.join(os.path.dirname(os.path.abspath(SPEC)), "audio-*.wav")):
    datas += [(_wav, ".")]

# Bundle the accessible Help/User Guide page and the License Agreement
# page, both plain HTML files sitting next to this spec file - see
# gui.py's on_open_help (F1 / Help menu) and on_open_license, which
# open these with the user's default web browser. Unlike the audio
# clips and Tesseract bundle above, these two are NOT optional - they
# ship with the app itself, so both files are required to exist next
# to this main.spec file at build time (if either is missing here,
# PyInstaller will fail with a clear "file not found" error rather
# than silently producing a build where F1/Help open nothing).
for _html_name in ("help.html", "license.html"):
    _html_path = os.path.join(os.path.dirname(os.path.abspath(SPEC)), _html_name)
    datas += [(_html_path, ".")]

# Bundle a portable copy of Tesseract OCR itself, so end users get
# fully working offline OCR (see pdf_processor.configure_tesseract)
# WITHOUT installing Tesseract separately and WITHOUT picking a
# language pack themselves - every language whose .traineddata file
# you've included below ships right inside the .exe.
#
# This is NOT automatic the way the Python-package bundling above is -
# PyInstaller only understands Python packages; Tesseract OCR is a
# separate native program, not a Python package, so it has to be
# copied in as plain files. To set this up (one-time, on YOUR build
# machine only - end users never do any of this):
#
#   1. You already have Tesseract OCR installed (e.g. via the
#      UB-Mannheim installer) - find that install folder, normally
#      C:\Program Files\Tesseract-OCR.
#   2. Copy that ENTIRE folder - tesseract.exe, every .dll sitting
#      next to it, AND the whole tessdata subfolder, unchanged - into
#      a new folder named exactly "tesseract-bundle", placed right
#      next to this main.spec file (i.e. AuraReader\tesseract-bundle\).
#   3. Inside your copy's tessdata subfolder, keep only the
#      .traineddata files for the language(s) you actually want to
#      ship - eng.traineddata is required at minimum (it's Tesseract's
#      own default/fallback language); add ben.traineddata,
#      hin.traineddata, etc. for whichever others you want every end
#      user to have automatically, with nothing for them to download.
#      Each .traineddata file is tens of MB, so only include what you
#      actually need - this is what ends up inside the final .exe.
#   4. Run PyInstaller again. If tesseract-bundle\ exists, everything
#      below picks it up automatically and end users get working
#      offline OCR out of the box. If it doesn't exist yet, this block
#      is silently skipped and the built .exe falls back to requiring
#      a separately-installed system Tesseract, exactly like before
#      this existed - nothing breaks either way.
#
# No changes are needed to AuraReader.iss for this - its [Files]
# section already includes this dist folder's ENTIRE contents
# (recursesubdirs), so the bundled tesseract\ subfolder created here
# is automatically picked up by the installer too, with nothing extra
# for you to add there.
_tesseract_bundle_dir = os.path.join(
    os.path.dirname(os.path.abspath(SPEC)), "tesseract-bundle"
)
if os.path.isdir(_tesseract_bundle_dir):
    for _root, _dirs, _files in os.walk(_tesseract_bundle_dir):
        for _fname in _files:
            _full = os.path.join(_root, _fname)
            _rel_dir = os.path.relpath(_root, _tesseract_bundle_dir)
            _dest_dir = os.path.join("tesseract", _rel_dir) if _rel_dir != "." else "tesseract"
            # tesseract.exe and its DLLs go through `binaries` (native
            # code); everything else (tessdata\*.traineddata, license
            # files, etc.) goes through `datas` (plain data files) -
            # PyInstaller copies both verbatim either way, this split
            # just matches what each list is conventionally for.
            if _fname.lower().endswith(".dll") or _fname.lower() == "tesseract.exe":
                binaries += [(_full, _dest_dir)]
            else:
                datas += [(_full, _dest_dir)]


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='main',
    # Embeds AuraReader's own version/product metadata (Company Name,
    # Product Name, File Description, File/Product Version - see that
    # file's own header comment) directly into the built main.exe, so
    # anything that reads a Windows executable's version resource -
    # Explorer's Properties > Details tab, NVDA's "Say Product Version"
    # command, the taskbar/Alt+Tab tooltip, UAC prompts, etc. - reports
    # AuraReader's own details instead of whatever generic ones the
    # PyInstaller bootloader stub would otherwise carry. This ONLY
    # takes effect for the actual built main.exe; running via
    # "python main.py" from source always reports python.exe's own
    # version info instead, since that's genuinely the executable doing
    # the running in that case - no version-file option can change
    # that, it's inherent to how Windows version resources work.
    version='version_info.txt',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX compression deliberately turned OFF (was upx=True): UPX-packed executables are a well-known, heavily-weighted
    # heuristic signal antivirus engines (including Windows Defender)
    # use to flag files as suspicious, since it's the same packing
    # technique real malware commonly uses to hide its contents. It
    # also means Defender's real-time scanner has to unpack the exe in
    # memory before it can even scan it, which is a meaningful part of
    # why a freshly-installed, unsigned PyInstaller app's first launch
    # can feel sluggish. Turning UPX off makes the built .exe somewhat
    # larger on disk, but is one of the standard, well-documented fixes
    # for both the false-positive AND first-run-lag issues together.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='main',
)
