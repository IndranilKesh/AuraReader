"""
pdf_processor.py
------------------
Wraps PyMuPDF (fitz) to:
  - report page count
  - render a page to PNG bytes (for sending to Gemini as OCR input)
  - extract *real* hyperlink annotations for a page (OCR alone cannot
    recover a clickable URL from a scanned image, so we pull the link
    metadata directly from the PDF, when it exists)
  - extract a page's already-embedded text layer as semantic HTML,
    entirely locally/offline (see extract_page_html_offline) - used
    instead of Gemini OCR when the user chooses Offline Mode
  - as a fallback for scanned/handwritten pages that have no text
    layer to read, run a LOCAL OCR engine (Tesseract, via pytesseract)
    directly on this machine (see extract_page_html_local_ocr) - this
    is what lets Offline Mode still read a scanned page, without ever
    touching the network the way Gemini OCR does
"""

import html as html_lib
import io
import json
import os
import collections
import re
import shutil
import statistics
import unicodedata
import sys

import fitz  # PyMuPDF
from PIL import Image  # required for image-file (JPG/PNG/etc.) support - see ImageDocument below.
                        # Kept as a hard, unconditional import (unlike pytesseract/ImageOps below):
                        # Pillow is already a hard requirement in requirements.txt, and image-file
                        # support needs it for BOTH Online Mode (just re-encoding to PNG for Gemini)
                        # and Offline Mode, not only for local OCR - so it shouldn't be gated behind
                        # the same optional-local-OCR try/except as pytesseract/ImageOps are.

try:
    import pytesseract
    from PIL import ImageOps
    _PYTESSERACT_IMPORTABLE = True
except ImportError:
    _PYTESSERACT_IMPORTABLE = False


# Extensions ImageDocument (see below) accepts as a directly-OCR'able
# image, and what gui.py's Open Document file picker offers alongside
# *.pdf. Kept here (not in gui.py) since this is fundamentally a
# "what can pdf_processor read" fact, not a GUI fact.
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

# The embedded-file (PDF attachment) name export_formats.to_accessible_pdf
# writes its OCR data payload under, and try_load_aurareader_payload (just
# below) looks for - see that function's own docstring for the full
# "self-recognizing PDF" mechanism this is part of.
AURAREADER_PDF_PAYLOAD_NAME = "aurareader-ocr-data"


def try_load_aurareader_payload(path: str):
    """Checks whether the PDF at `path` carries AuraReader's own
    embedded OCR-data attachment (written by
    export_formats.to_accessible_pdf / _embed_pages_payload when a
    document is exported in OCR Format) - meaning this exact PDF was
    previously exported BY AuraReader itself, from a document that's
    already been fully OCR'd, with real headings/lists/tables/links
    already captured. Returns the embedded payload dict
    ({"title": str, "pages": {"1": html, "2": html, ...}}) if present,
    so gui.py's _open_aurareader_pdf_payload can load it directly with
    no re-OCR and no page-range selection - the exact same page
    content, with the exact same structure, as when it was originally
    exported, regardless of whether this copy is being opened on the
    same computer that exported it or a completely different one the
    file was sent to.

    Returns None for an ordinary PDF with no such attachment -
    including a typed/born-digital PDF never touched by AuraReader at
    all, AND an AuraReader "Original Format" image PDF (see
    export_formats.to_image_pdf), which has no OCR'd text to embed in
    the first place and is never expected to carry this attachment.
    Callers should treat None as "read/OCR this normally, nothing
    special going on", never as an error - and in fact this function
    itself never raises: any problem at all opening the file or
    reading out the attachment (a corrupt file, a PDF that happens to
    have some unrelated attachment under a colliding name, etc.) is
    treated exactly the same as "no payload present", which is always
    the safe fallback here."""
    try:
        doc = fitz.open(path)
        try:
            if AURAREADER_PDF_PAYLOAD_NAME not in doc.embfile_names():
                return None
            blob = doc.embfile_get(AURAREADER_PDF_PAYLOAD_NAME)
            payload = json.loads(blob.decode("utf-8"))
            if not isinstance(payload, dict) or "pages" not in payload:
                return None
            return payload
        finally:
            doc.close()
    except Exception:
        return None

RENDER_DPI = 300  # good balance of OCR accuracy vs. payload size/speed (used for the online Gemini path)
LOCAL_OCR_RENDER_DPI = 450  # local Tesseract OCR benefits from more pixel detail than Gemini's vision
                            # model needs, especially for intricate conjunct characters in scripts like
                            # Bengali - this only affects the local-OCR render, not what's sent to Gemini,
                            # so it doesn't affect online-mode payload size or quota use at all.

_BULLET_RE = re.compile(r'^[\u2022\u25CF\u2023\u2043\u25AA\-\*]\s+')
_NUMBERED_RE = re.compile(r'^(\d+[.)]|[a-zA-Z][.)])\s+')

# Above this fraction of a page's lines being classified as SOME level
# of heading, the size-based heuristic is treated as unreliable for
# that particular page rather than trusted outright - see
# _apply_heading_sanity_cap. A real page normally has a handful of
# headings among many body lines; anywhere near half (or more) of all
# lines "being a heading" is a sign the page's own size/height data
# doesn't have the clean, bimodal split the heuristic assumes (bold
# body text, a very noisy scan, an unusual font, etc.) rather than a
# genuinely heading-heavy document - and reading a wall of misfired
# "heading level N" announcements before almost every single line is a
# far worse screen-reader experience than simply not detecting headings
# on that one page at all.
_HEADING_FRACTION_CAP = 0.35

_HEADING_TAG_RE = re.compile(r'^<h([1-3])>')

# --------------------------------------------------------------------
# Shared paragraph/list/heading builder + Indic-script helpers.
#
# Both extract_page_html_offline (a typed PDF's own text) and
# extract_page_html_local_ocr (Tesseract output) used to emit ONE <p>
# PER VISUAL LINE. A six-line paragraph became six separate paragraphs,
# so a sentence was cut in half at every line break - for a screen
# reader user that means paragraph navigation lands mid-sentence and
# every line break reads as a pause. Both now hand PARAGRAPHS (lists of
# lines) to _paragraphs_to_elements, which rejoins wrapped lines into
# one <p>, one heading, or one list item.
#
# These are module-level functions (not methods) on purpose:
# ImageDocument borrows PDFDocument.extract_page_html_local_ocr, and
# only re-wraps a fixed set of helpers as staticmethods (see the
# comment there) - a module-level function needs no such wiring.
# --------------------------------------------------------------------
_LATIN_JUNK_RE = re.compile(r'^[A-Za-z_|]{1,6}$')
_LATIN_BLACKLIST = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_|"


_LIGATURES = {
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi",
    "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st",
}
_LIGATURE_TABLE = str.maketrans(_LIGATURES)


def _normalize_ligatures(text: str) -> str:
    """Typeset PDFs store "fi", "fl", "ffi"... as single ligature code
    points. Left as-is, a screen reader may stumble on them and a
    search for "first" never matches "\ufb01rst". Expanded to the plain
    letters they stand for."""
    return text.translate(_LIGATURE_TABLE)


def _is_indic_char(ch: str) -> bool:
    return 0x0900 <= ord(ch) <= 0x0DFF


def _indic_letter_stats(text: str):
    """(indic_letters, all_letters) - combining vowel signs (Mc/Mn)
    count as letters of their script, since in Bengali and the other
    Indic scripts they are part of a word, not punctuation."""
    indic = total = 0
    for ch in text:
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "M"):
            total += 1
            if _is_indic_char(ch):
                indic += 1
    return indic, total


def _join_wrapped_lines(texts: list) -> str:
    """Joins the visual lines of ONE paragraph back into running text.
    Only a line ending in a soft hyphen, or a plain hyphen directly
    after a letter with the next line starting in a lowercase Latin
    letter ("inter-" / "national"), is glued without a space; every
    other line break becomes a single space. Bengali and other Indic
    text never uses end-of-line hyphenation, so it is always joined
    with a plain space."""
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("\u00ad"):
            out = out[:-1] + t
        elif (out.endswith("-") and len(out) > 1 and out[-2].isalpha()
              and t[:1].isalpha() and t[:1].islower() and t[:1].isascii()):
            out = out[:-1] + t
        else:
            out = out + " " + t
    return out


_TERMINAL_PUNCT_RE = re.compile(r'[.!?\u0964\u0965\u2026]["\'\u201d\u2019)\]]*$')


def _split_block_into_paragraphs(block_lines: list) -> list:
    """Splits one block of lines (a PyMuPDF text block, or one of
    Tesseract's own paragraphs) into real paragraphs. Both sources get
    this wrong in opposite directions: PyMuPDF may put several
    paragraphs in one block (LaTeX), and Tesseract may glue
    separate single-line paragraphs into one. Two cues are used:

      1. A vertical gap clearly larger than the block's own normal
         line gap (measured against the block itself, so double-spaced
         text is not mistaken for one paragraph per line).
      2. A line that ends a sentence (. ? ! or the Bengali/Hindi
         danda) and stops clearly short of the block's right edge -
         the way a paragraph's last line looks. A justified or wrapped
         line that ends a sentence still runs to the margin, so it is
         not split. A wrong split here only ever lands on a sentence
         boundary, which is harmless for reading."""
    if len(block_lines) < 2:
        return [block_lines] if block_lines else []
    gaps = [block_lines[i]["y0"] - block_lines[i - 1]["y1"] for i in range(1, len(block_lines))]
    line_h = statistics.median([max(1.0, l["y1"] - l["y0"]) for l in block_lines])
    med_gap = statistics.median(gaps) if len(gaps) >= 2 else 0.0
    gap_threshold = max(med_gap, 0.0) + 0.45 * line_h

    have_x = all("x0" in l and "x1" in l for l in block_lines)
    if have_x:
        right_edge = max(l["x1"] for l in block_lines)
        width = right_edge - min(l["x0"] for l in block_lines)
    paragraphs, current = [], [block_lines[0]]
    for i in range(1, len(block_lines)):
        prev, line = block_lines[i - 1], block_lines[i]
        split = gaps[i - 1] > gap_threshold
        if (not split and have_x and width > 0
                and _TERMINAL_PUNCT_RE.search(prev["text"])
                and (right_edge - prev["x1"]) > 0.12 * width):
            split = True
        if split:
            paragraphs.append(current)
            current = []
        current.append(line)
    paragraphs.append(current)
    return paragraphs


def _paragraphs_to_elements(paragraphs: list, median_size: float) -> list:
    """paragraphs: list of paragraphs, each a list of line dicts with
    keys text, size, y0 (y1 optional). Returns [(y_position, html)].

    - bullet/numbered lines become <li> items grouped into <ul>/<ol>;
      a following non-marker line of the SAME paragraph continues that
      item instead of becoming a stray paragraph
    - consecutive lines of the same size class inside one paragraph
      become ONE <h1>/<h2>/<h3>/<p> (a heading that wraps onto two
      lines is still a single heading)
    - the heading sanity cap is applied by LINE count (as before): if
      more than _HEADING_FRACTION_CAP of all lines would be headings,
      the size heuristic is not trusted for this page and every
      heading becomes a plain paragraph."""
    def size_class(size):
        if size >= median_size * 1.6:
            return "h1"
        if size >= median_size * 1.3:
            return "h2"
        if size >= median_size * 1.15:
            return "h3"
        return "p"

    def is_list_line(text, cls):
        # A bullet is always a list item. A "1." / "a)" marker is a list
        # item only at body size: "2. Key points" set in a larger font
        # is a numbered HEADING, not a one-item list.
        if _BULLET_RE.match(text):
            return True
        return bool(_NUMBERED_RE.match(text)) and cls == "p"

    classes = {}
    total_lines = heading_lines = 0
    for pi, para in enumerate(paragraphs):
        for li, ln in enumerate(para):
            cls = size_class(ln["size"])
            classes[(pi, li)] = cls
            if is_list_line(ln["text"], cls):
                continue
            total_lines += 1
            if cls != "p":
                heading_lines += 1
    # A fraction needs enough lines to mean anything: on a 2-line page,
    # "1 heading of 2 lines" is just a title and a sentence, not a
    # sign that the size heuristic misfired.
    distrust_headings = total_lines >= 6 and heading_lines / total_lines > _HEADING_FRACTION_CAP

    elements = []
    list_items, list_tag, list_start_y = [], "ul", 0.0

    def flush_list():
        if list_items:
            items_html = "".join(f"<li>{item}</li>" for item in list_items)
            elements.append((list_start_y, f"<{list_tag}>{items_html}</{list_tag}>"))
        list_items.clear()

    for pi, para in enumerate(paragraphs):
        run_cls, run_texts, run_y = None, [], 0.0
        item_open = False

        def flush_run():
            nonlocal run_cls, run_texts
            if run_texts:
                body = html_lib.escape(_join_wrapped_lines(run_texts))
                tag = run_cls if run_cls else "p"
                elements.append((run_y, f"<{tag}>{body}</{tag}>"))
            run_cls, run_texts = None, []

        for li, ln in enumerate(para):
            text = ln["text"]
            bullet_match = _BULLET_RE.match(text)
            numbered_match = _NUMBERED_RE.match(text)
            if is_list_line(text, classes[(pi, li)]):
                flush_run()
                match = bullet_match or numbered_match
                tag = "ol" if numbered_match else "ul"
                if not list_items:
                    list_tag, list_start_y = tag, ln["y0"]
                elif tag != list_tag:
                    flush_list()
                    list_tag, list_start_y = tag, ln["y0"]
                list_items.append(html_lib.escape(text[match.end():]))
                item_open = True
                continue
            if item_open and list_items:
                list_items[-1] = _join_wrapped_lines([list_items[-1], html_lib.escape(text)])
                continue
            flush_list()
            cls = classes[(pi, li)]
            if distrust_headings and cls != "p":
                cls = "p"
            if run_texts and cls != run_cls:
                flush_run()
            if not run_texts:
                run_cls, run_y = cls, ln["y0"]
            run_texts.append(text)
        flush_run()
    flush_list()
    return elements


def _cell_text(blocks: list, cell_bbox) -> str:
    """Text inside one table cell, rebuilt from the page's own text
    spans (whose text already carries the real spaces). PyMuPDF's
    Table.extract() was found to drop spaces ("BigSizeContainer") and
    scramble multi-line cells ("Sr No\n. ." for "Sr. No."), which a
    screen reader then reads as nonsense. Spans whose centre lies in
    the cell are grouped into lines top-to-bottom, left-to-right, and
    joined with single spaces."""
    x0, y0, x1, y1 = cell_bbox
    found = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        for line in b.get("lines", []):
            for sp in line.get("spans", []):
                text = _normalize_ligatures(sp.get("text", ""))
                if not text.strip():
                    continue
                sx0, sy0, sx1, sy1 = sp["bbox"]
                cx, cy = (sx0 + sx1) / 2, (sy0 + sy1) / 2
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    found.append((cy, sx0, text))
    if not found:
        return ""
    found.sort()
    lines, current, last_cy = [], [], None
    for cy, sx0, text in found:
        if last_cy is not None and abs(cy - last_cy) > 2.5:
            lines.append(current)
            current = []
        current.append((sx0, text))
        last_cy = cy
    lines.append(current)
    joined = " ".join("".join(t for _, t in sorted(line)) for line in lines)
    return re.sub(r"\s+", " ", joined).strip()


def _table_to_html(blocks: list, table) -> str:
    """A real accessible table: the first row becomes <th scope="col">
    cells inside <thead> (so NVDA can announce the column name while
    moving through a column with Ctrl+Alt+Arrow), the rest <td> cells
    inside <tbody>. A table with a single row has no header."""
    rows = list(table.rows)
    if not rows:
        return ""
    out = []
    for ri, row in enumerate(rows):
        header = ri == 0 and len(rows) > 1
        tag = "th" if header else "td"
        attr = ' scope="col"' if header else ""
        cells = "".join(
            f"<{tag}{attr}>{html_lib.escape(_cell_text(blocks, cb) if cb else '')}</{tag}>"
            for cb in row.cells
        )
        out.append(f"<tr>{cells}</tr>")
    if len(rows) > 1:
        return f"<table><thead>{out[0]}</thead><tbody>{''.join(out[1:])}</tbody></table>"
    return f"<table><tbody>{''.join(out)}</tbody></table>"


def _reread_latin_junk_words(image, entries: list, lang_primary: str) -> None:
    """Tesseract's Indic models sometimes read an Indic word (very
    often the last word plus the danda) as a short run of Latin letters
    - "ara", "Arar" - at LOW confidence. Measured on test scans this
    was the most common remaining Bengali error. For such a token, on a
    line that is otherwise clearly Indic, the word's own box is read
    again with every Latin letter forbidden, so the engine has to pick
    an Indic reading. The result replaces the junk only if it actually
    contains Indic characters; otherwise the original is left alone.
    Plain English words inside a Bengali page are untouched: they are
    normally read with high confidence, and only tokens below 85 are
    ever candidates."""
    if not entries or not _PYTESSERACT_IMPORTABLE:
        return
    by_line = {}
    for e in entries:
        by_line.setdefault(e["key"], []).append(e)
    for words in by_line.values():
        others = [w for w in words if not (_LATIN_JUNK_RE.match(w["text"]) and 0 <= w["conf"] < 85)]
        indic, total = _indic_letter_stats(" ".join(w["text"] for w in others))
        if indic < 3 or total == 0 or indic / total < 0.7:
            continue
        for w in words:
            if not (_LATIN_JUNK_RE.match(w["text"]) and 0 <= w["conf"] < 85):
                continue
            pad = max(4, int(w["height"] * 0.35))
            left = max(0, w["left"] - pad)
            top = max(0, w["top"] - pad)
            try:
                crop = image.crop((left, top, w["left"] + w["width"] + pad, w["top"] + w["height"] + pad))
                d = pytesseract.image_to_data(
                    crop, lang=lang_primary,
                    config=f"--oem 1 --psm 8 -c tessedit_char_blacklist={_LATIN_BLACKLIST}",
                    output_type=pytesseract.Output.DICT,
                )
            except Exception:
                continue
            new_text = " ".join(t.strip() for t in d.get("text", []) if t.strip())
            if new_text and any(_is_indic_char(c) for c in new_text):
                w["text"] = new_text


def _apply_heading_sanity_cap(elements: list) -> list:
    """Takes a list of (y_position, html_string) elements (as built by
    extract_page_html_offline / extract_page_html_local_ocr) and, if
    more than _HEADING_FRACTION_CAP of them are some level of heading,
    downgrades every <h1>/<h2>/<h3> back to a plain <p> (keeping its
    text - just dropping the heading semantics), leaving table and
    list elements untouched either way since those are never
    misclassified by this size heuristic in the first place (they're
    matched by their own bullet/number pattern or PyMuPDF's own table
    detection, not by size)."""
    heading_count = sum(1 for _, html in elements if _HEADING_TAG_RE.match(html))
    if not elements or heading_count / len(elements) <= _HEADING_FRACTION_CAP:
        return elements

    fixed = []
    for y0, html in elements:
        match = _HEADING_TAG_RE.match(html)
        if match:
            level = match.group(1)
            html = "<p>" + html[len(f"<h{level}>"):-len(f"</h{level}>")] + "</p>"
        fixed.append((y0, html))
    return fixed

# Maps the script names Tesseract's own orientation/script detection
# (OSD) reports (see _detect_language below) to the Tesseract LANGUAGE
# code that script most likely corresponds to - used to automatically
# pick a language instead of requiring the user to set one by hand.
# Deliberately only the common, mostly-unambiguous cases: several
# scripts (e.g. Latin) are shared by many languages Tesseract can't
# tell apart from the script alone, so those are left for the user's
# own configured language (config_manager.get_ocr_language) to decide.
_SCRIPT_TO_LANG = {
    "Bengali": "ben",
    "Devanagari": "hin",
    "Arabic": "ara",
    "Cyrillic": "rus",
    "Han": "chi_sim",
    "Hiragana": "jpn",
    "Katakana": "jpn",
    "Hangul": "kor",
    "Greek": "ell",
    "Thai": "tha",
    "Tamil": "tam",
    "Telugu": "tel",
    "Gujarati": "guj",
    "Gurmukhi": "pan",
    "Kannada": "kan",
    "Malayalam": "mal",
    "Oriya": "ori",
    "Armenian": "hye",
    "Hebrew": "heb",
    "Georgian": "kat",
}

# Common install locations the popular UB-Mannheim Windows installer for
# Tesseract OCR uses by default, checked as a fallback if "tesseract"
# isn't already on PATH - covers the typical install without requiring
# the user to edit PATH themselves or hunt for a settings screen.
_COMMON_TESSERACT_PATHS = [
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
]


# Asking Tesseract for its version starts the tesseract.exe program, which
# can take a good part of a second (antivirus scans it every time). Once it
# has answered "ok" the answer is remembered; configure_tesseract() forgets
# it again when the location is changed. A "not found" answer is never
# remembered, so installing Tesseract later is noticed straight away.
_LOCAL_OCR_OK = False


def local_ocr_status() -> str:
    """More detailed than is_local_ocr_available()'s plain True/False -
    tells apart the two, genuinely different ways local OCR can be
    unavailable, so error messages can say exactly what to fix instead
    of a single generic "not installed" that might send the user
    chasing the wrong thing:

      "ok"               - ready to use.
      "package_missing"  - the pytesseract/Pillow PYTHON packages
                            themselves aren't installed (`pip install
                            -r requirements.txt` wasn't run, or wasn't
                            run in the environment/exe build being
                            used) - this is a completely separate
                            install from Tesseract OCR itself, and
                            installing one does NOT install the other.
      "binary_missing"   - the Python packages ARE installed, but the
                            actual Tesseract OCR PROGRAM couldn't be
                            found or run (not on PATH, not in the
                            common install locations, or a custom
                            config_manager.get_tesseract_path() that
                            doesn't point at a working install)."""
    global _LOCAL_OCR_OK
    if not _PYTESSERACT_IMPORTABLE:
        return "package_missing"
    if _LOCAL_OCR_OK:
        return "ok"
    try:
        pytesseract.get_tesseract_version()
        _LOCAL_OCR_OK = True
        return "ok"
    except Exception:
        return "binary_missing"


def _bundled_tesseract_dir() -> str:
    """The "tesseract" folder shipped directly alongside this app's own
    bundled data (or, when running from source rather than a built
    .exe, alongside this .py file) - see main.spec's bundling block,
    which copies a portable Tesseract install here at build time IF
    the developer has set one up (entirely optional - see that spec
    file's comments). Returns the folder path regardless of whether it
    actually exists; configure_tesseract below is what actually checks
    for tesseract.exe inside it.

    IMPORTANT: uses sys._MEIPASS when frozen, NOT
    os.path.dirname(sys.executable) - those are NOT the same directory
    for a modern PyInstaller onedir build. PyInstaller 6+ places
    bundled `datas`/`binaries` files inside a "_internal" subfolder
    next to main.exe, not directly beside it - sys.executable's own
    directory is only where main.exe ITSELF lives. sys._MEIPASS is
    PyInstaller's own documented, version-stable way of pointing at
    wherever it actually put the bundled files, regardless of the
    exact folder name or onedir-vs-onefile layout - see
    gui.py._bundled_resource_path for the fuller explanation (this
    function had the identical bug until it did too)."""
    if getattr(sys, "frozen", False):
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "tesseract")


def _configure_tesseract_exe(explicit_path: str = None) -> None:
    """Points pytesseract at the Tesseract OCR program on this machine,
    so is_local_ocr_available()/extract_page_html_local_ocr can find it
    without the user having to add it to PATH by hand. Tries, in order:

      1. An explicit path (e.g. from config_manager.get_tesseract_path,
         if the user has deliberately set one) - always wins, even
         over a bundled copy, since the user chose it on purpose.
      2. A bundled copy shipped directly alongside this app (see
         _bundled_tesseract_dir / main.spec) - if present, this is
         what makes offline OCR work for an end user with ZERO
         separate install and zero language-picking, since whichever
         .traineddata language files were bundled are simply already
         there. Also points TESSDATA_PREFIX at the bundled tessdata
         folder, so Tesseract finds those language files even though
         they're not sitting in whatever location it would otherwise
         look in by default.
      3. PATH itself (a normal system-wide Tesseract install).
      4. The common default install locations above (a normal
         installer-based Tesseract install that didn't add itself to
         PATH).

    Safe to call even if pytesseract isn't installed at all - it's
    just a no-op in that case. Called once, at app startup (see
    gui.py)."""
    if not _PYTESSERACT_IMPORTABLE:
        return
    if explicit_path and os.path.isfile(explicit_path):
        pytesseract.pytesseract.tesseract_cmd = explicit_path
        return

    bundled_dir = _bundled_tesseract_dir()
    bundled_exe = os.path.join(bundled_dir, "tesseract.exe")
    if os.path.isfile(bundled_exe):
        pytesseract.pytesseract.tesseract_cmd = bundled_exe
        bundled_tessdata = os.path.join(bundled_dir, "tessdata")
        if os.path.isdir(bundled_tessdata):
            os.environ["TESSDATA_PREFIX"] = bundled_tessdata
        return

    if shutil.which("tesseract"):
        return  # pytesseract finds it on PATH automatically
    for candidate in _COMMON_TESSERACT_PATHS:
        if os.path.isfile(candidate):
            pytesseract.pytesseract.tesseract_cmd = candidate
            return


# ======================================================================
# Accurate ("best") OCR language data.
#
# Tesseract ships - and most installers and bundles include - the "fast"
# language models: small and quick, but clearly less accurate. For Bengali
# the difference is large: on the same page the fast model read "ট্রেন" as
# "টন" and dropped the dot of "ভিড়", while the accurate (tessdata_best)
# model read every word correctly. A blind user cannot see which model is
# in use, so the app (a) can fetch the accurate model itself into a folder
# it controls, (b) prefers that folder when it exists, and (c) says so when
# a fast Indic model is what is being used.
# ======================================================================
ACCURATE_LANGUAGES = [
    ("ben", "Bengali"), ("hin", "Hindi"), ("tam", "Tamil"), ("tel", "Telugu"),
    ("kan", "Kannada"), ("mal", "Malayalam"), ("guj", "Gujarati"), ("mar", "Marathi"),
    ("pan", "Punjabi"), ("ori", "Odia"), ("asm", "Assamese"), ("nep", "Nepali"),
]
_FAST_MODEL_MAX_BYTES = 3_000_000    # the quick Indic models are 1-3 MB; the accurate ones 6-13 MB
_ACCURATE_MIN_BYTES = 5_000_000
_ACCURATE_URL = "https://github.com/tesseract-ocr/tessdata_best/raw/main/{lang}.traineddata"


def language_name(code: str) -> str:
    return dict(ACCURATE_LANGUAGES).get(code, code)


def user_tessdata_dir() -> str:
    """Folder (under the app's own data folder, so no administrator rights
    are ever needed) holding the accurate language files this app
    downloaded. Used in preference to any other tessdata folder when it is
    complete - see _apply_user_tessdata."""
    import config_manager
    return os.path.join(config_manager.get_config_dir(), "tessdata")


def active_tessdata_dir() -> str:
    """The tessdata folder Tesseract is actually using right now."""
    env = os.environ.get("TESSDATA_PREFIX", "")
    if env and os.path.isdir(env):
        return env
    exe = ""
    if _PYTESSERACT_IMPORTABLE:
        exe = getattr(pytesseract.pytesseract, "tesseract_cmd", "") or ""
    exe = shutil.which(exe) or exe
    if exe and os.path.isfile(exe):
        candidate = os.path.join(os.path.dirname(exe), "tessdata")
        if os.path.isdir(candidate):
            return candidate
    return ""


def _apply_user_tessdata() -> None:
    """Points Tesseract at the downloaded accurate-data folder, if there is
    one and it is complete (English and the script-detection file are
    needed beside the downloaded language; download_accurate_language
    copies them in). Tesseract reads TESSDATA_PREFIX when each OCR run
    starts, so this takes effect immediately, for bundled, system-wide and
    custom-path installs alike."""
    try:
        d = user_tessdata_dir()
        if (os.path.isfile(os.path.join(d, "eng.traineddata"))
                and os.path.isfile(os.path.join(d, "osd.traineddata"))
                and len([f for f in os.listdir(d) if f.endswith(".traineddata")]) >= 3):
            os.environ["TESSDATA_PREFIX"] = d
    except Exception:
        pass


def configure_tesseract(explicit_path: str = None) -> None:
    """Finds the Tesseract program (see _configure_tesseract_exe for the
    order tried) and then prefers the app's own downloaded accurate
    language data (see _apply_user_tessdata). Safe to call repeatedly."""
    global _LOCAL_OCR_OK
    _LOCAL_OCR_OK = False
    _configure_tesseract_exe(explicit_path)
    _apply_user_tessdata()


def ocr_model_is_fast(lang_code: str) -> bool:
    """True when this computer's Tesseract is using the small, quick - and
    noticeably less accurate - model for an Indic language. Judged by file
    size (the quick models are 1-3 MB, the accurate ones 6-13 MB), because
    nothing else in the file says which kind it is."""
    if lang_code not in dict(ACCURATE_LANGUAGES):
        return False
    folder = active_tessdata_dir()
    path = os.path.join(folder, f"{lang_code}.traineddata") if folder else ""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    return 0 < size < _FAST_MODEL_MAX_BYTES


def download_accurate_language(lang_code: str, progress=None) -> str:
    """Downloads the accurate model for `lang_code` from the official
    tessdata_best repository into user_tessdata_dir(), makes sure the
    other languages already installed (English, script detection...) are
    alongside it, switches Tesseract over to that folder, and confirms
    Tesseract can see the language. progress(percent) is called as it goes.
    Writes to a temporary file first and only renames it into place once
    complete and plausible, so an interrupted download never leaves a
    broken language file behind. Raises on any failure with a readable
    message."""
    import urllib.request
    if lang_code not in dict(ACCURATE_LANGUAGES):
        raise ValueError(f"No accurate model is offered for language code '{lang_code}'.")
    if not is_local_ocr_available():
        raise RuntimeError("Tesseract OCR was not found on this computer.")

    dest_dir = user_tessdata_dir()
    os.makedirs(dest_dir, exist_ok=True)

    # Bring along what is already installed, so switching folders removes
    # nothing (English, script detection, any other language).
    source = active_tessdata_dir()
    if source and os.path.abspath(source) != os.path.abspath(dest_dir):
        for name in os.listdir(source):
            target = os.path.join(dest_dir, name)
            if name.endswith(".traineddata") and name != f"{lang_code}.traineddata" and not os.path.exists(target):
                shutil.copy2(os.path.join(source, name), target)

    final = os.path.join(dest_dir, f"{lang_code}.traineddata")
    part = final + ".part"
    request = urllib.request.Request(
        _ACCURATE_URL.format(lang=lang_code), headers={"User-Agent": "AuraReader"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response, open(part, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            got, last_pct = 0, -1
            while True:
                chunk = response.read(262144)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                if progress and total:
                    pct = got * 100 // total
                    if pct != last_pct:
                        last_pct = pct
                        progress(pct)
        if got < _ACCURATE_MIN_BYTES or (total and got != total):
            raise RuntimeError("The download was incomplete. Please try again.")
        os.replace(part, final)
    except Exception:
        try:
            os.remove(part)
        except OSError:
            pass
        raise

    _apply_user_tessdata()
    if lang_code not in get_available_languages():
        raise RuntimeError("The file was downloaded, but Tesseract could not load it.")
    return final


def is_local_ocr_available() -> bool:
    """True if a local Tesseract OCR install was actually found and
    works - used both to decide whether extract_page_html_local_ocr
    can be tried at all, and to tell the user up front (in the
    Offline Mode dialog) whether scanned pages will be readable this
    time or not. See local_ocr_status() above for WHY it's False, if
    that matters to the caller."""
    return local_ocr_status() == "ok"


def get_available_languages() -> list:
    """The Tesseract language codes actually installed on this
    machine right now (e.g. ["eng", "ben", "hin"]) - used by gui.py's
    "Set Offline OCR Language..." dialog so the user can pick from
    what's really there instead of guessing a code and finding out it
    doesn't exist only after trying to OCR a page. Returns an empty
    list if Tesseract itself isn't available at all."""
    if not is_local_ocr_available():
        return []
    try:
        return sorted(pytesseract.get_languages(config=""))
    except Exception:
        return []


def is_language_available(lang_code: str) -> bool:
    """Whether a single Tesseract language code's trained-data file
    (e.g. "ben" for Bengali) is actually installed - each non-English
    language needs its own separate file installed alongside
    Tesseract itself (see extract_page_html_local_ocr's own docstring
    for why getting this wrong produces garbled-looking, not
    obviously-wrong, OCR output rather than a clear error)."""
    return lang_code in get_available_languages()


# Bengali and Devanagari marks that attach AFTER (or below/above) their
# consonant, never before it: chandrabindu/anusvara/visarga, nukta, aa/ii/
# u/uu/vocalic-r signs, virama. A word can never begin with one, so a space
# in front of one is always a mistake in the text layer - and, unlike the
# pre-base signs (i, e, ai, o, au), they are not how genuinely corrupt
# legacy-font text shows itself, so removing the space does not hide that.
_POST_BASE_SIGNS = frozenset(
    chr(c) for c in (
        0x0981, 0x0982, 0x0983, 0x09BC, 0x09BE, 0x09C0, 0x09C1, 0x09C2, 0x09C3, 0x09C4, 0x09CD, 0x09D7,
        0x0901, 0x0902, 0x0903, 0x093C, 0x093E, 0x0940, 0x0941, 0x0942, 0x0943, 0x0944, 0x094D,
    )
)


def _repaired_blocks(page) -> list:
    """The page's text blocks (same structure as page.get_text("dict")),
    with the fake in-word spaces of Word's Bengali PDF export removed.

    Word's PDF export with fonts such as ShonarBangla writes a SPACE
    CHARACTER inside a word - between a consonant and its vowel sign
    ("\u0987\u0989\u09b0 \u09cb\u09aa\u09c7\u09b0" for "\u0987\u0989\u09b0\u09cb\u09aa\u09c7\u09b0") - because the sign is built from
    separate glyph pieces. Screen readers then read "\u0987\u0989\u09b0" and "\u09cb\u09aa\u09c7\u09b0" as two
    words, and the corrupt-text check below (a word may never START with
    a vowel sign) condemned the whole page as scrambled, though every
    letter was right.

    What tells a fake space from a real one is its width. In the sample
    file a real word space in the font is 0.21 em wide (2,995 of 3,201
    spaces between Bengali letters); the 206 others were 0.38 to 0.65 em,
    and 203 of those sat directly before a vowel sign. So a space is
    dropped only when (a) it has an Indic character on both sides and
    (b) its width differs from that font's normal space width, measured
    from the page itself. Genuinely corrupt legacy-font text has ordinary
    word spaces before its stray vowel signs, so it is not repaired and
    is still detected. Pages without Indic text take the plain fast path.

    Every span in the returned blocks has its "text" set (as get_text(
    "dict") would), so callers need no changes."""
    text = page.get_text()
    if not any(_is_indic_char(c) for c in text):
        return page.get_text("dict").get("blocks", [])

    raw = page.get_text("rawdict").get("blocks", [])

    # Pass 1: this page's normal space width, per font, in em.
    samples = {}
    for b in raw:
        if b.get("type") != 0:
            continue
        for line in b.get("lines", []):
            for sp in line.get("spans", []):
                cs, size = sp.get("chars", []), max(sp.get("size", 1), 1)
                for i in range(1, len(cs) - 1):
                    if cs[i]["c"] == " " and cs[i - 1]["c"] != " " and cs[i + 1]["c"] != " ":
                        w = (cs[i]["bbox"][2] - cs[i]["bbox"][0]) / size
                        samples.setdefault(sp.get("font", ""), []).append(round(w, 2))
    normal = {}
    for font, widths in samples.items():
        if len(widths) >= 8:
            value, count = collections.Counter(widths).most_common(1)[0]
            if count / len(widths) >= 0.5:
                normal[font] = value

    # Pass 2: rebuild each span's text without the fake spaces.
    for b in raw:
        if b.get("type") != 0:
            continue
        for line in b.get("lines", []):
            for sp in line.get("spans", []):
                cs, size, font = sp.get("chars", []), max(sp.get("size", 1), 1), sp.get("font", "")
                out = []
                i, n = 0, len(cs)
                while i < n:
                    ch = cs[i]["c"]
                    if ch != " ":
                        out.append(ch)
                        i += 1
                        continue
                    # A run of one or more spaces (Word sometimes writes two
                    # fake ones in a row). It is "inside a word" when an
                    # Indic character sits on both sides of the whole run.
                    j = i
                    while j < n and cs[j]["c"] == " ":
                        j += 1
                    between_indic = (i > 0 and j < n
                                     and _is_indic_char(cs[i - 1]["c"]) and _is_indic_char(cs[j]["c"]))
                    before_post_sign = between_indic and cs[j]["c"] in _POST_BASE_SIGNS
                    for c in cs[i:j]:
                        if before_post_sign:
                            continue          # a space can never precede such a mark
                        if (between_indic and font in normal
                                and abs((c["bbox"][2] - c["bbox"][0]) / size - normal[font]) > 0.03):
                            continue          # odd-width fake in-word space - drop it
                        out.append(" ")
                    i = j
                sp["text"] = "".join(out)
    return raw


def _blocks_text(blocks: list) -> str:
    """Plain text of blocks from _repaired_blocks: spans joined per line,
    lines per block - what the corrupt-text check should be judging."""
    lines = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        for line in b.get("lines", []):
            lines.append("".join(sp.get("text", "") for sp in line.get("spans", [])))
    return "\n".join(lines)


def _letter_runs(word: str) -> list:
    """Maximal runs of letters and combining marks (plus zero-width
    joiners) in a word - punctuation, digits and spaces end a run. Done by
    Unicode category on purpose: Python's \\w does not count Indic vowel
    signs (category Mc/Mn) as word characters and would cut a Bengali word
    in pieces at every vowel sign."""
    runs, current = [], []
    for ch in word:
        if unicodedata.category(ch)[0] in ("L", "M") or ch in "\u200c\u200d":
            current.append(ch)
        elif current:
            runs.append("".join(current))
            current = []
    if current:
        runs.append("".join(current))
    return runs


def text_layer_looks_unreliable(text: str) -> bool:
    """True if a PDF page's embedded text layer looks CORRUPT rather
    than genuinely typed text - so callers should read the page's
    rendered pixels (OCR) instead of trusting it.

    A text layer can be present, non-empty, and still wrong. The
    common real-world case is a Bengali (or other Indic-script) PDF
    produced with an old legacy font: the file has no usable Unicode
    mapping, so extraction yields letters stored in VISUAL order
    (the vowel sign that sits left of a consonant comes out BEFORE it,
    so "\u09ac\u09bf\u09b0\u09be\u099f" is read back with the sign
    first) with stray Latin-extended or even Devanagari characters
    standing in for glyphs that had no mapping. The page looks perfect
    on screen; the text under it is garbage. Two signatures catch that
    without any dictionary:

      1. A WORD THAT BEGINS WITH A DEPENDENT VOWEL SIGN / MARK
         (an Indic combining mark, categories Mc/Mn) - impossible in
         real text, since such a mark must follow a consonant. Visual-
         order text produces these constantly.
      2. A word mixing an Indic letter with a Latin letter or a
         letter of a different Indic script - stray glyph substitutes.
         (Plain Latin words next to Indic ones are normal and not
         counted; only a single word containing both is suspicious.)

    A small tolerance (a few percent of Indic words) keeps one odd
    token - a URL glued to a word, say - from condemning a good page.
    Separately, a page where over 2% of characters are U+FFFD,
    private-use, or control characters is unreliable in any script.

    Text with no Indic content is never judged by 1 or 2, so ordinary
    English/European typed PDFs (accented letters included) always
    pass."""
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return False

    junk = sum(
        1 for ch in chars
        if ch == "\ufffd" or 0xE000 <= ord(ch) <= 0xF8FF
        or (unicodedata.category(ch) == "Cc")
    )
    if junk / len(chars) > 0.02:
        return True

    def is_indic(ch):
        return 0x0900 <= ord(ch) <= 0x0DFF

    indic_words = 0
    bad_words = 0
    for word in text.split():
        indic_chars = [ch for ch in word if is_indic(ch)]
        if not indic_chars:
            continue
        indic_words += 1
        if unicodedata.category(word[0]) in ("Mc", "Mn") and is_indic(word[0]):
            bad_words += 1
            continue
        # Judge each unbroken run of letters/marks separately. Genuine
        # bilingual text glues Bengali endings to English transliterations
        # with punctuation - "(kara)-\u09b0", "participle\u2019-\u098f" - so the
        # WORD mixes scripts although no run does. Corrupt legacy-font text
        # mixes them inside one run ("\u09ac\u09bf\u099c\u09cd\u099e\u09be\u09aa\u00c2\u09a8").
        mixed = False
        for run in _letter_runs(word):
            run_scripts = {(ord(ch) - 0x0900) // 0x80 for ch in run
                           if is_indic(ch) and unicodedata.category(ch).startswith("L")}
            run_foreign = any(unicodedata.category(ch).startswith("L") and not is_indic(ch) for ch in run)
            if len(run_scripts) > 1 or (run_scripts and run_foreign):
                mixed = True
                break
        if mixed:
            bad_words += 1

    if indic_words < 3:
        return bad_words >= 1 and indic_words >= 1 and bad_words / indic_words >= 0.5
    return bad_words / indic_words > 0.03


class PDFDocument:
    def __init__(self, path: str):
        self.path = path
        self.doc = fitz.open(path)
        # Set for real by extract_page_html_local_ocr each time it
        # runs - see that method and _detect_language for why this
        # can end up different from whatever language was originally
        # passed in (automatic script detection may have overridden
        # it). gui.py reads this right after the call to show the
        # user which language ACTUALLY got used.
        self.last_ocr_language = "eng"

    @property
    def page_count(self) -> int:
        return self.doc.page_count

    def merge_pdf(self, path: str) -> int:
        """Appends every page of the PDF at `path` onto the END of this
        document (see gui.py's _append_pdf_pages / _paste_pdf) -
        "import a second PDF, its pages continue as new pages right
        after this document's current last page" - using PyMuPDF's own
        insert_pdf, which copies pages directly at the PDF object
        level (no re-rendering to an image and back, so no quality
        loss either way). Returns the number of pages that were just
        added.

        Raises on failure (not a valid/readable PDF, encrypted with no
        accessible password, etc.) - caller is expected to catch and
        show a friendly error. This document's own existing pages are
        untouched either way: insert_pdf only ever adds pages on
        success, so a failure here can't corrupt or lose anything
        already open."""
        other = fitz.open(path)
        try:
            added = other.page_count
            self.doc.insert_pdf(other)
            return added
        finally:
            other.close()

    def native_page_kind(self, page_number_1_based: int) -> str:
        """Why Open without OCR got no text from this page, so the person
        is told the TRUE reason instead of one blanket warning:

          "scrambled" - the page has embedded text but it looks corrupt
                        (see text_layer_looks_unreliable)
          "picture"   - no text, but the page carries a picture or
                        drawing (a book cover, a photo, a scanned
                        page...)
          "blank"     - nothing on the page at all
          "text"      - the page has usable text (not a failure)"""
        try:
            page = self.doc[page_number_1_based - 1]
            text = _blocks_text(_repaired_blocks(page))
            if text.strip():
                return "scrambled" if text_layer_looks_unreliable(text) else "text"
            if page.get_images() or page.get_drawings():
                return "picture"
            return "blank"
        except Exception:
            return "picture"

    # Unicode block start -> Tesseract language code, for the Indic scripts.
    _SCRIPT_LANG = (
        (0x0980, 0x09FF, "ben"), (0x0900, 0x097F, "hin"), (0x0A00, 0x0A7F, "pan"),
        (0x0A80, 0x0AFF, "guj"), (0x0B00, 0x0B7F, "ori"), (0x0B80, 0x0BFF, "tam"),
        (0x0C00, 0x0C7F, "tel"), (0x0C80, 0x0CFF, "kan"), (0x0D00, 0x0D7F, "mal"),
    )

    def native_text_language(self, page_number_1_based: int) -> str:
        """Tesseract language code for the script of this page's built-in
        text, or "" if it has no Indic text. Used when a page's built-in text
        is too damaged to read but must be OCR'd instead: even damaged text
        still shows WHICH script the page is in (a page full of Bengali
        letters is Bengali whatever else is wrong with it), which is far more
        reliable than letting OCR guess from a short or decorative page - a
        title page read as English came out as nonsense. Only languages
        actually installed for Tesseract are returned."""
        try:
            text = self.doc[page_number_1_based - 1].get_text()
        except Exception:
            return ""
        counts = collections.Counter()
        for ch in text:
            o = ord(ch)
            for lo, hi, code in self._SCRIPT_LANG:
                if lo <= o <= hi:
                    counts[code] += 1
                    break
        if not counts:
            return ""
        code = counts.most_common(1)[0][0]
        try:
            installed = set(get_available_languages())
        except Exception:
            installed = set()
        return code if code in installed else ""

    def detect_text_layer(self, max_samples: int = 6) -> str:
        """\"typed\", \"scanned\" or \"mixed\" - decided from a handful of
        pages spread across the document (first, last and evenly in
        between), so it stays instant even for a 500-page file. A page
        counts as typed when it has real embedded text that does not
        look corrupt (see text_layer_looks_unreliable). gui.py uses this
        to pre-select \"Open without OCR\" for typed documents and an
        OCR engine for scanned ones; the person can always override it."""
        n = self.page_count
        if n <= 0:
            return "scanned"
        if n <= max_samples:
            indexes = list(range(n))
        else:
            indexes = sorted({round(i * (n - 1) / (max_samples - 1)) for i in range(max_samples)})
        typed = 0
        for i in indexes:
            try:
                text = _blocks_text(_repaired_blocks(self.doc[i]))
            except Exception:
                continue
            if len(text.strip()) >= 25 and not text_layer_looks_unreliable(text):
                typed += 1
        if typed == 0:
            return "scanned"
        if typed / len(indexes) >= 0.8:
            return "typed"
        return "mixed"

    def render_page_png(self, page_number_1_based: int, dpi: int = None) -> bytes:
        """Render a page (1-based index) to PNG bytes at `dpi` (defaults
        to RENDER_DPI - see extract_page_html_local_ocr for where a
        higher override is used instead)."""
        page = self.doc[page_number_1_based - 1]
        zoom = (dpi or RENDER_DPI) / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        return pix.tobytes("png")

    def get_links(self, page_number_1_based: int):
        """
        Return a list of {"url": str, "text": str} for real hyperlink
        annotations on the page (digital PDFs only - scanned pages
        without a text layer will simply have no entries here).
        """
        page = self.doc[page_number_1_based - 1]
        links = []
        for link in page.get_links():
            uri = link.get("uri")
            if not uri:
                continue
            rect = fitz.Rect(link["from"])
            try:
                text = page.get_textbox(rect).strip()
            except Exception:
                text = ""
            if not text:
                text = uri
            links.append({"url": uri, "text": text})
        return links

    def extract_page_html_offline(self, page_number_1_based: int) -> str:
        """Builds a semantic HTML fragment for a page using ONLY the
        text already embedded in the PDF's own text layer - no OCR, no
        network call of any kind, so this works fully offline (see
        gui.py's Offline Mode). Only useful for born-digital PDFs (a
        real text layer already in the file); a purely scanned or
        handwritten page with no text layer will come back with little
        or nothing, since there is no OCR step here to read the image
        pixels themselves - the caller is expected to have already
        warned the user about exactly this limitation before offering
        Offline Mode.

        Reproduces layout as faithfully as a page-relative heuristic
        reasonably can, mirroring the same headings/paragraphs/lists/
        tables structure Gemini OCR produces, so saved/exported output
        looks and reads the same way either mode was used:
          - the largest font size(s) on THIS page become <h1>/<h2>/
            <h3>, judged relative to the page's own median span size
            (not a fixed point size, since that varies PDF to PDF).
            A page where an implausibly large share of lines would
            end up as headings (e.g. a document whose body text
            happens to render as bold, or otherwise has unusually
            little size variation) is treated as "this heuristic
            isn't reliable for this page" and falls back to plain
            paragraphs instead - see _apply_heading_sanity_cap.
          - lines starting with a bullet character, or a "1.", "1)",
            "a)" style marker, become <li> items grouped into <ul>/
            <ol>
          - any real table PyMuPDF's own table-detection finds is
            reproduced as <table><tr><td> and excluded from the
            regular paragraph pass below so its content isn't
            duplicated
          - everything else becomes a plain <p>
        Elements are stitched back together in top-to-bottom reading
        order by each element's own vertical position on the page.

        Returns "" - exactly as for a page with no text layer at all,
        so every caller already falls through to real OCR (Gemini
        online, Tesseract offline) - when the text layer is present but
        CORRUPT (see text_layer_looks_unreliable: legacy-font Bengali/
        Indic PDFs whose extracted text is out of order or full of stray
        characters while the page itself looks fine). Trusting such a
        layer is worse than OCR: it produces confidently wrong text."""
        page = self.doc[page_number_1_based - 1]

        # Read the page once, with Word's fake in-word Bengali spaces
        # removed (see _repaired_blocks), and judge THAT text.
        blocks = _repaired_blocks(page)
        try:
            if text_layer_looks_unreliable(_blocks_text(blocks)):
                return ""
        except Exception:
            pass

        # Tables first, since their content must be EXCLUDED from the
        # regular per-line pass below (otherwise every cell would also
        # show up a second time as its own stray paragraph).
        elements = []  # list of (y_position, html_string)
        table_rects = []
        try:
            tables = page.find_tables()
            for t in tables.tables:
                table_html = _table_to_html(blocks, t)
                if table_html:
                    elements.append((t.bbox[1], table_html))
                    table_rects.append(fitz.Rect(t.bbox))
        except Exception:
            pass

        # The page's own median span size - used as the "this page's
        # normal body text" baseline that headings are judged against,
        # since an absolute point-size cutoff would misfire wildly
        # between a dense small-print page and a large-print one.
        sizes = [
            span["size"]
            for b in blocks for line in b.get("lines", []) for span in line.get("spans", [])
            if span.get("text", "").strip()
        ]
        median_size = sorted(sizes)[len(sizes) // 2] if sizes else 12

        paragraphs = []
        for b in blocks:
            if b.get("type") != 0:
                continue  # image/other non-text block - offline mode is text-only
            block_rect = fitz.Rect(b.get("bbox", (0, 0, 0, 0)))
            if any(block_rect.intersects(tr) for tr in table_rects):
                continue  # already reproduced as a table above

            block_lines = []
            for line in b.get("lines", []):
                spans = line.get("spans", [])
                text = _normalize_ligatures("".join(s.get("text", "") for s in spans)).strip()
                if not text:
                    continue
                max_size = max((s.get("size", median_size) for s in spans), default=median_size)
                bbox = line.get("bbox", b.get("bbox", (0, 0, 0, 0)))
                block_lines.append({"text": text, "size": max_size, "x0": bbox[0], "x1": bbox[2],
                                    "y0": bbox[1], "y1": bbox[3]})
            paragraphs.extend(_split_block_into_paragraphs(block_lines))

        elements.extend(_paragraphs_to_elements(paragraphs, median_size))
        elements.sort(key=lambda e: e[0])
        # Deliberately returns "" (not a placeholder message) when
        # nothing was found - this page may simply be scanned/
        # handwritten with no text layer at all, and the caller
        # (gui.py's _ocr_worker) uses an EMPTY result as its signal to
        # try extract_page_html_local_ocr below as a fallback, before
        # ever showing the user a "nothing found" message.
        return "\n".join(html for _, html in elements)

    @staticmethod
    def _run_tesseract(image, lang: str) -> dict:
        """Runs Tesseract with a sequence of different page-segmentation
        modes (PSM), keeping the first one that actually finds any
        text, instead of betting the whole page on a single mode.

        Also always forces --oem 1 (LSTM-only recognition engine),
        which is generally more accurate than Tesseract's default
        combined legacy+LSTM mode on the modern trained-data files
        most languages ship as (including Tesseract's own "ben").

        No single PSM is right for every scanned page: Tesseract's own
        fully-automatic layout analysis (its default) usually works
        well, but occasionally finds zero text blocks at all on a
        page it can't confidently segment on its own - especially for
        scripts, spacing, or scan quality it's less sure about. When
        that happens, this retries with progressively more forceful
        assumptions - "treat this as one uniform block of text", then
        "sparse text, don't even try to find a real layout" - each a
        reasonable fallback for a different reason a page might defeat
        automatic segmentation.

        Returns whichever attempt's raw pytesseract.image_to_data
        result found at least one non-empty word, or the LAST
        attempt's (all-empty) result if none of them did - the caller
        treats an all-empty result as "no readable text on this
        page" either way, so it doesn't matter which empty result it
        gets back in that case."""
        last_result = {"text": []}
        for psm in (None, 6, 11):
            config = f"--oem 1{' --psm ' + str(psm) if psm is not None else ''}"
            try:
                result = pytesseract.image_to_data(
                    image, lang=lang, config=config, output_type=pytesseract.Output.DICT
                )
            except Exception:
                continue
            last_result = result
            if any(t.strip() for t in result.get("text", [])):
                return result
        return last_result

    @staticmethod
    def _preprocess_for_ocr(image):
        """Cheap, generic image cleanup that tends to help Tesseract's
        accuracy on a rendered PDF page - grayscale (Tesseract works
        on grayscale internally anyway; doing it up front avoids it
        guessing at a poor conversion of its own) plus an automatic
        contrast stretch (autocontrast), which sharpens the difference
        between text and background on scans that came out a little
        flat or low-contrast. This is intentionally conservative - no
        binarization/thresholding or deskewing, which help some scans
        and actively hurt others; autocontrast on grayscale is safe
        across nearly all cases."""
        try:
            return ImageOps.autocontrast(image.convert("L"))
        except Exception:
            return image

    @staticmethod
    def _detect_language(image, configured_lang: str) -> str:
        """Best-effort AUTOMATIC language detection, used ONLY when
        the user hasn't explicitly chosen a language of their own
        (i.e. `configured_lang` is still "eng", Tesseract's - and this
        app's - own default). The moment someone has deliberately set
        a language via gui.py's "Set Offline OCR Language...", that
        choice is trusted completely and this function is a no-op -
        auto-detection existing to help people who haven't set
        anything is not a reason to ever second-guess someone who has.

        This distinction matters in practice, not just in principle:
        Tesseract's own orientation-and-script detection (OSD), which
        this relies on, is genuinely unreliable on a page with very
        little text on it - a large, sparse, stylized book-title page
        being a textbook example - and can confidently report the
        wrong script there even though it works well on a normal,
        dense paragraph. Overriding an explicit, correct, user-chosen
        language with a bad guess on exactly the pages OSD is weakest
        on was a real regression, not a hypothetical one.

        Uses Tesseract's own OSD to identify which SCRIPT the page is
        written in (e.g. "Bengali", "Latin"), then maps that to the
        closest installed Tesseract LANGUAGE via _SCRIPT_TO_LANG
        above. This is genuinely script detection, not language
        detection - it can tell Bengali from Latin, but can't tell
        English from French, both Latin script - so for a shared/
        ambiguous script this quietly falls back to "eng" instead of
        guessing further.

        Falls back to `configured_lang` (unchanged) whenever: a
        language has already been explicitly configured, OSD itself
        isn't available (some Tesseract installs don't include
        osd.traineddata), OSD's own confidence in the script it
        detected is too low to trust, the detected script isn't in
        the map above, or the corresponding language's trained data
        isn't actually installed on this machine."""
        if configured_lang != "eng":
            return configured_lang

        try:
            osd = pytesseract.image_to_osd(image, output_type=pytesseract.Output.DICT)
            script = osd.get("script", "")
            script_conf = float(osd.get("script_conf", 0) or 0)
        except Exception:
            return configured_lang

        # Below this, OSD itself is telling us it isn't confident -
        # exactly the situation that produced a wrong-script guess on
        # a sparse title page in testing. Better to fall back to
        # "eng" (Tesseract's own default) than trust a low-confidence
        # guess on a script neither the user nor OSD is sure about.
        MIN_SCRIPT_CONFIDENCE = 1.5
        if script_conf < MIN_SCRIPT_CONFIDENCE:
            return configured_lang

        detected_lang = _SCRIPT_TO_LANG.get(script)
        if detected_lang and is_language_available(detected_lang):
            return detected_lang
        return configured_lang

    def extract_page_html_local_ocr(self, page_number_1_based: int, lang: str = "eng") -> str:
        """Fallback for scanned/handwritten pages that have no
        existing text layer for extract_page_html_offline to read -
        called by gui.py's _ocr_worker only when that comes back
        empty AND Offline Mode is active. Runs Tesseract OCR directly
        on THIS machine via pytesseract - a genuinely different OCR
        engine from Gemini, chosen specifically because it works with
        no network call and no API key at all, so a scanned page can
        still be read while offline. Requires the separate Tesseract
        OCR program to be installed locally (see configure_tesseract /
        is_local_ocr_available) - raises RuntimeError with a plain-
        language explanation if it isn't, rather than a confusing
        traceback.

        `lang` is Tesseract's own language code (e.g. "eng", "ben",
        or "ben+eng" to try both) - see config_manager.get_ocr_language
        / gui.py's "Set Offline OCR Language..." menu item, which is
        where the caller gets this from. Getting this wrong is the
        single most common cause of garbled-looking Offline Mode OCR
        results: Tesseract does NOT auto-detect the script it's
        looking at - asking it to read, say, Bengali text while it's
        still set to "eng" does not fail loudly, it just forces every
        glyph through the wrong trained model and produces exactly
        the kind of mixed-up, partially-plausible-looking nonsense
        that's easy to mistake for a low-quality scan rather than a
        wrong-language setting - and the reverse mistake (an English
        document opened while the setting is still "ben" from a
        previous document) is just as real, and looks like unreadable
        digit/symbol noise rather than obviously-wrong text. To soften
        that second case specifically, this ALWAYS also considers
        English alongside whatever's configured (see the
        effective_lang/tesseract_lang combining logic below) - the
        configured/detected language stays the primary read, English
        rides along so plain digits and Latin text stay legible even
        when the "wrong" language is still set. Each non-English
        language also needs its OWN separate trained-data file
        installed alongside Tesseract (see is_language_available
        below) - this raises a clear RuntimeError naming exactly which
        one is missing, rather than silently falling back to English.

        Tesseract is reliable for printed/typed scanned text, but is
        NOT a match for Gemini's online OCR on handwriting - expect
        handwritten scanned pages to come through poorly or not at
        all even with Tesseract installed.

        Layout is rebuilt with the same page-relative heading/list
        heuristic extract_page_html_offline uses (including the same
        sanity cap that falls back to plain paragraphs if it would
        otherwise call an implausible fraction of the page's lines
        headings), just working from Tesseract's own word-level output
        (grouped back into lines by its block/paragraph/line numbering)
        instead of the PDF's own text spans, since a scanned image has
        no such structure of its own to read. See _run_tesseract above
        for the actual recognition step - it retries a couple of
        different page-segmentation strategies if the first one finds
        nothing, rather than this method giving up after a single
        attempt."""
        status = local_ocr_status()
        if status == "package_missing":
            raise RuntimeError(
                "Local OCR isn't available - the pytesseract/Pillow Python packages aren't "
                "installed. These are separate from the Tesseract OCR program itself: even if "
                "Tesseract is already installed on this computer, this app also needs its own "
                "Python packages for it. Run \"pip install -r requirements.txt\" in the same "
                "environment this app runs from (or rebuild the .exe after doing so), then try "
                "again."
            )
        if status == "binary_missing":
            raise RuntimeError(
                "Local OCR isn't available - the Tesseract OCR program itself couldn't be "
                "found or run on this computer, even though its Python packages are installed. "
                "Install it from https://github.com/UB-Mannheim/tesseract/wiki (or, if it's "
                "already installed somewhere non-standard, set its exact location in this "
                "app's Tesseract Path setting), then try again."
            )

        for code in lang.split("+"):
            if not is_language_available(code):
                raise RuntimeError(
                    f"Local OCR can't read this page - the '{code}' language data for "
                    "Tesseract isn't installed. Download "
                    f"{code}.traineddata from "
                    "https://github.com/tesseract-ocr/tessdata (or tessdata_best for higher "
                    "accuracy) and place it in Tesseract's own \"tessdata\" folder (typically "
                    "C:\\Program Files\\Tesseract-OCR\\tessdata), then try again."
                )

        png_bytes = self.render_page_png(page_number_1_based, dpi=LOCAL_OCR_RENDER_DPI)
        image = Image.open(io.BytesIO(png_bytes))
        processed = self._preprocess_for_ocr(image)

        # Try to automatically detect the actual script on the page and
        # prefer that over the configured/passed-in language, if
        # detection found something usable - see _detect_language's own
        # docstring for exactly when it does vs. doesn't override.
        effective_lang = self._detect_language(processed, lang)

        # Whatever language ends up chosen, always ALSO ask Tesseract to
        # consider English alongside it (unless it already IS English) -
        # combining language packs is a normal, supported Tesseract
        # feature (Tesseract tries all given languages per word/line and
        # keeps whichever reads best), not a compromise. This exists
        # specifically because the configured language (see
        # config_manager.get_ocr_language) is a single, sticky, app-wide
        # setting the user sets once and may forget to change back - a
        # document that's actually in English opened while the setting
        # is still "ben" from a previous Bengali document would
        # otherwise be forced ENTIRELY through the Bengali model, with
        # no path back to English even for plain digits and Latin
        # letters, producing exactly the kind of unreadable numeric/
        # symbol garbage that motivated this. Combining with English
        # costs a little recognition speed, not accuracy - it doesn't
        # make genuinely Bengali text read any worse.
        if effective_lang != "eng" and is_language_available("eng"):
            tesseract_lang = f"{effective_lang}+eng"
        else:
            tesseract_lang = effective_lang

        # self.last_ocr_language is set here specifically so gui.py can
        # show the user which language ACTUALLY got used (auto-detected
        # and/or combined with English) rather than just echoing back
        # whatever was configured, which would be misleading the moment
        # either of the above changes it.
        self.last_ocr_language = tesseract_lang

        data = self._run_tesseract(processed, tesseract_lang)

        # Basic noise cleanup before grouping into lines: Tesseract's
        # per-word confidence score (conf, roughly 0-100; -1 marks
        # non-word entries like block/line separators, not a real
        # word to filter) reliably flags near-certain garbage - stray
        # marks it mistook for a character, the odd artifact from the
        # scan itself. CONF_THRESHOLD is deliberately low: this is
        # meant to strip only near-zero-confidence noise, not anything
        # merely imperfect, since being too aggressive here would
        # throw away real (if uncertain) text along with genuine junk.
        # Separately, a token that's ENTIRELY 1-2 punctuation/symbol
        # characters with no letter or digit in it at all (stray dots,
        # dashes, brackets Tesseract occasionally invents) is dropped
        # outright regardless of confidence - it's never a real word
        # on its own in any script this app supports.
        CONF_THRESHOLD = 10
        JUNK_TOKEN_RE = re.compile(r'^(?:[^\w\s]{1,2}|_+|\|+)$', re.UNICODE)

        entries = []
        n = len(data.get("text", []))
        for i in range(n):
            text = data["text"][i].strip()
            if not text:
                continue
            try:
                conf = float(data.get("conf", [])[i])
            except (TypeError, ValueError, IndexError):
                conf = -1
            if conf != -1 and conf < CONF_THRESHOLD:
                continue
            if JUNK_TOKEN_RE.match(text):
                continue
            entries.append({
                "text": text, "conf": conf,
                "left": data["left"][i], "top": data["top"][i],
                "width": data["width"][i], "height": data["height"][i],
                "key": (data["block_num"][i], data["par_num"][i], data["line_num"][i]),
            })

        if not entries:
            return (
                "<p>[Local OCR found no readable text on this scanned page. It works best "
                "on clear, printed text - handwriting or very low-quality scans may not be "
                "recognized.]</p>"
            )

        # Indic pages only: fix low-confidence Latin junk ("ara", "Arar")
        # that stands in for a Bengali/Hindi/etc. word - see
        # _reread_latin_junk_words. Uses the page's own primary
        # (non-English) language, never the "+eng" combination, so the
        # second read cannot fall back into the same mistake.
        primary_lang = next((c for c in effective_lang.split("+") if c != "eng"), "")
        if primary_lang:
            _reread_latin_junk_words(processed, entries, primary_lang)

        heights = [e["height"] for e in entries]
        median_height = sorted(heights)[len(heights) // 2] if heights else 20

        # Tesseract numbers every word by (block, paragraph, line).
        # Group by (block, paragraph) so the lines of one paragraph are
        # rejoined into ONE paragraph (see _paragraphs_to_elements)
        # instead of becoming one <p> per visual line, and order the
        # words of each line by their horizontal position.
        grouped = {}
        for e in entries:
            block, par, line = e["key"]
            grouped.setdefault((block, par), {}).setdefault(line, []).append(e)

        paragraphs = []
        for pkey in sorted(grouped):
            para_lines = []
            for line_num in sorted(grouped[pkey]):
                words = sorted(grouped[pkey][line_num], key=lambda w: w["left"])
                text = " ".join(w["text"] for w in words).strip()
                if not text:
                    continue
                # Median, not max, of this line's own word heights: a
                # single noisy word can have a wildly inflated height
                # without the rest of the line being bigger. (And
                # statistics.median, not sorted()[len//2], which picks the
                # upper middle value for an even word count - that bug is
                # what once made short 2-word lines misfire as headings.)
                line_height = statistics.median([w["height"] for w in words])
                y0 = min(w["top"] for w in words)
                y1 = max(w["top"] + w["height"] for w in words)
                para_lines.append({
                    "text": text, "size": line_height, "y0": y0, "y1": y1,
                    "x0": min(w["left"] for w in words),
                    "x1": max(w["left"] + w["width"] for w in words),
                })
            paragraphs.extend(_split_block_into_paragraphs(para_lines))

        elements = _paragraphs_to_elements(paragraphs, median_height)
        elements.sort(key=lambda e: e[0])
        return "\n".join(html for _, html in elements)

    def close(self):
        self.doc.close()


class ImageDocument:
    """Wraps one or more plain image files (JPG/JPEG/PNG/BMP/TIFF/WEBP -
    see IMAGE_EXTENSIONS) so they can be OCR'd, displayed, saved, and
    exported through EXACTLY the same pipeline gui.py already uses for
    a PDFDocument - every image becomes one "page", in the order
    given. gui.py's OCR worker, save/export code, and everything else
    only ever calls page_count / render_page_png / get_links /
    extract_page_html_offline / extract_page_html_local_ocr / close on
    "self.pdf" - it never checks what concrete type self.pdf actually
    is - so this class only needs to implement that same small
    interface to be a fully working drop-in replacement for a batch of
    images instead of a PDF. See gui.py's _open_pdf_path for where one
    or the other gets constructed.

    Online Mode needs no changes at all beyond this class existing:
    gui.py's _ocr_worker calls self.pdf.render_page_png(page_num) and
    sends the bytes straight to Gemini exactly like it does for a real
    PDF page - Gemini itself doesn't know or care whether those PNG
    bytes originally came from rendering a PDF page or from a JPG file
    someone photographed on their phone.

    A plain image obviously has no PDF hyperlink annotations or
    embedded PDF text layer the way a born-digital PDF can - so
    get_links always returns [] and extract_page_html_offline always
    returns "" (empty), which is deliberate: gui.py's own
    _ocr_worker already treats an empty extract_page_html_offline
    result as "no text layer here, fall back to local OCR" and shows
    its own friendly status messages if local OCR isn't available -
    reusing that existing fallback here means this class doesn't need
    to duplicate any of that logic itself."""

    def __init__(self, paths):
        # Accept either a single path (str) or a list of paths (a
        # multi-image "batch" - e.g. several photographed pages of the
        # same document opened together, sorted by filename by
        # gui.py's on_upload so page order is predictable).
        self.paths = [paths] if isinstance(paths, str) else list(paths)
        if not self.paths:
            raise ValueError("No image file(s) given.")
        self._validate_paths(self.paths)
        self.last_ocr_language = "eng"
        # The pristine, never-modified path for each page, kept
        # separately from self.paths (which gets swapped to point at a
        # refined copy once a page has been through refine_pages - see
        # that method). A FORCED re-refine (gui.py's on_refine_images,
        # F5) always re-derives from here, never from an already-
        # refined derivative - refining a refined copy would compound
        # each step (auto_crop cropping an already-cropped image,
        # deskew straightening an already-straight one, etc.) instead
        # of giving the same, predictable result as refining the
        # original a second time.
        self._original_paths = list(self.paths)
        # 1-based page numbers that have already been through
        # refine_pages() at least once - see that method's own
        # docstring for why this set exists (so refining twice never
        # re-processes an already-refined page unless force=True is
        # passed).
        self._refined_pages = set()

    @staticmethod
    def _validate_paths(paths) -> None:
        """Fails fast, with a clear message, if any of `paths` genuinely
        can't be opened as an image at all - rather than only
        discovering that later, mid-OCR, on whichever page happens to
        be processed first. Shared by __init__ and append_paths."""
        for p in paths:
            with Image.open(p) as img:
                img.verify()

    def append_paths(self, new_paths) -> None:
        """Adds one or more image files as new pages onto the END of
        this document - the "open image 1, let it OCR, press Ctrl+O
        again to add image 2 as page 2, and so on" workflow (see
        gui.py's _append_image_pages). Same upfront validation as
        __init__, for the same reason."""
        new_paths = [new_paths] if isinstance(new_paths, str) else list(new_paths)
        self._validate_paths(new_paths)
        self.paths.extend(new_paths)
        self._original_paths.extend(new_paths)

    def insert_paths(self, after_page: int, new_paths) -> list:
        """Inserts one or more image files as new pages immediately
        AFTER 1-based page number `after_page` (0 inserts at the very
        start), shifting every existing page after that point up by
        however many were inserted - the "copy an image file in File
        Explorer, paste it into AuraReader" workflow (Ctrl+V - see
        gui.py's on_paste_image/_insert_image_page), which lands the
        pasted page right after wherever you're currently reading
        rather than always tacking it onto the very end the way
        append_paths does.

        Same upfront validation as __init__/append_paths. Returns the
        list of new 1-based page numbers the inserted images now
        occupy - e.g. inserting 2 images after page 5 of a 10-page
        document returns [6, 7], with the old pages 6-10 now sitting
        at 8-12. Callers (gui.py) are responsible for correspondingly
        shifting any already-OCR'd content (self.pages_html) at or
        after the insertion point, since that's owned by gui.py, not
        tracked by this class - same division of responsibility as
        swap_pages."""
        new_paths = [new_paths] if isinstance(new_paths, str) else list(new_paths)
        self._validate_paths(new_paths)

        index = max(0, min(after_page, len(self.paths)))
        count = len(new_paths)

        self.paths[index:index] = new_paths
        self._original_paths[index:index] = new_paths

        # Every already-refined page at or after the insertion point
        # just moved up by `count` positions - renumber
        # self._refined_pages to match, so "refined" status stays
        # attached to the correct IMAGE rather than to whichever page
        # number used to point at it.
        self._refined_pages = {
            (n + count if n > after_page else n) for n in self._refined_pages
        }

        return list(range(after_page + 1, after_page + 1 + count))

    def refine_pages(self, page_numbers=None, force: bool = False) -> list:
        """Runs image_refine.refine_image_file (auto-crop, deskew,
        auto-orient - see that module) on the given 1-based page
        numbers, ALWAYS starting from that page's original, untouched
        source file (self._original_paths - see __init__ for why),
        and replaces self.paths for each one with the refined copy's
        path so every later render_page_png/OCR call for that page
        automatically picks up the refined version. The ORIGINAL image
        files themselves are never touched - see refine_image_file's
        own docstring.

        page_numbers=None (the default) means "every page" (subject to
        the not-yet-refined filter below). force=False (the default):
        a page already in self._refined_pages is silently skipped -
        safe to call more than once without redoing work, e.g. gui.py's
        automatic refine-on-import only ever wants to touch genuinely
        new pages. force=True (gui.py's on_refine_images / F5)
        deliberately re-runs refine_image_file even on an
        already-refined page - always against that page's ORIGINAL
        file, never its already-refined copy - for someone explicitly
        asking to redo the refine step (e.g. auto-orient guessed
        wrong the first time, or Tesseract wasn't available yet when
        it first ran but is now).

        Returns the list of page numbers actually (re-)refined
        (excludes ones skipped as already-refined when force=False,
        and any that failed - see below). A page whose
        refine_image_file call itself raises (corrupt file, disk full,
        etc.) is left exactly as it was before this call (its previous
        working self.paths entry, refined or not, is untouched) rather
        than aborting every other page in the batch - "Refine Images"
        doing 9 out of 10 pages is far better than one bad file
        silently blocking all 10."""
        import image_refine

        if page_numbers is None:
            candidates = list(range(1, self.page_count + 1))
        else:
            candidates = list(page_numbers)
        if not force:
            candidates = [n for n in candidates if n not in self._refined_pages]

        refined = []
        for n in candidates:
            try:
                new_path = image_refine.refine_image_file(self._original_paths[n - 1])
            except Exception:
                continue
            self.paths[n - 1] = new_path
            self._refined_pages.add(n)
            refined.append(n)
        return refined

    def swap_pages(self, page_a: int, page_b: int) -> None:
        """Swaps the two given 1-based page numbers' underlying image
        files in place - the "Move Up"/"Move Down" reordering feature
        (see gui.py's on_move_page_up/on_move_page_down), for when a
        multi-image selection didn't come out in the intended reading
        order (e.g. selecting a whole folder's worth of files doesn't
        guarantee the order they arrive in matches page order).

        Swaps self.paths, self._original_paths, AND each page's
        refined-state (self._refined_pages) together, so a page that
        was already refined stays "refined" after moving to its new
        position, and one that wasn't stays not-refined - refined-ness
        belongs to the underlying image, not to whichever page number
        happens to be showing it at the moment.

        Only touches this document's own page order - callers (see
        gui.py's _move_current_page) are responsible for correspondingly
        swapping any already-OCR'd content for these same two page
        numbers, since OCR results (pages_html) are owned by gui.py,
        not tracked by this class."""
        if page_a == page_b:
            return
        i, j = page_a - 1, page_b - 1
        self.paths[i], self.paths[j] = self.paths[j], self.paths[i]
        self._original_paths[i], self._original_paths[j] = (
            self._original_paths[j], self._original_paths[i]
        )
        a_refined = page_a in self._refined_pages
        b_refined = page_b in self._refined_pages
        self._refined_pages.discard(page_a)
        self._refined_pages.discard(page_b)
        if b_refined:
            self._refined_pages.add(page_a)
        if a_refined:
            self._refined_pages.add(page_b)

    @property
    def page_count(self) -> int:
        return len(self.paths)

    def render_page_png(self, page_number_1_based: int, dpi: int = None) -> bytes:
        """`dpi` is accepted (and ignored) only so this matches
        PDFDocument.render_page_png's signature exactly - a plain
        image file has a fixed pixel size of its own already; there's
        no PDF page to re-render at a different resolution the way
        PDFDocument does. Re-encodes to PNG (converting to RGB first,
        which also flattens things like a transparent PNG's alpha
        channel or a CMYK JPEG onto a plain background) so the bytes
        handed to Gemini/Tesseract are always a normal RGB PNG
        regardless of the original file's own format or color mode."""
        path = self.paths[page_number_1_based - 1]
        with Image.open(path) as img:
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            return buf.getvalue()

    def get_links(self, page_number_1_based: int):
        return []  # a plain image file has no hyperlink annotations of its own

    def detect_text_layer(self, max_samples: int = 6) -> str:
        return "scanned"  # a plain image never has an embedded text layer

    def native_page_kind(self, page_number_1_based: int) -> str:
        return "picture"  # a plain image file is always just a picture

    def native_text_language(self, page_number_1_based: int) -> str:
        return ""  # no built-in text at all

    def extract_page_html_offline(self, page_number_1_based: int) -> str:
        # No embedded text layer to read on a plain image - always
        # empty, so gui.py's existing "fall back to local OCR" logic
        # (see this class's own docstring) takes over automatically.
        return ""

    # Reused as-is from PDFDocument: local Tesseract OCR only cares
    # about self.render_page_png(...) and a couple of small static
    # helpers, none of which are PDF-specific - see that method's own
    # docstring in PDFDocument for exactly how it works.
    #
    # The three helpers below are wrapped in staticmethod(...) here
    # deliberately, even though PDFDocument already declares them with
    # @staticmethod itself: accessing e.g. PDFDocument._preprocess_for_ocr
    # via the class unwraps the staticmethod descriptor back down to a
    # plain function, and assigning that plain function as a NEW class
    # attribute here (without re-wrapping it) would make Python treat
    # it as an ordinary instance method on ImageDocument instead - so
    # self._preprocess_for_ocr(image) would silently call the
    # underlying function as _preprocess_for_ocr(self, image), one
    # positional argument too many for a function defined to take just
    # (image). extract_page_html_local_ocr doesn't need this - it was
    # already a normal instance method on PDFDocument, so it already
    # expects a leading self and needs no re-wrapping here.
    extract_page_html_local_ocr = PDFDocument.extract_page_html_local_ocr
    _run_tesseract = staticmethod(PDFDocument._run_tesseract)
    _preprocess_for_ocr = staticmethod(PDFDocument._preprocess_for_ocr)
    _detect_language = staticmethod(PDFDocument._detect_language)

    def close(self):
        pass  # nothing persistent is held open - each render_page_png call opens/closes its own file handle
