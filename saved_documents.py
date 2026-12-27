"""
saved_documents.py
--------------------
Lets the user save an OCR'd document (the pages processed so far) so it
can be reopened quickly later, without re-uploading the PDF and paying
for OCR again.

Where things live:
  - By default, the actual OCR'd page content for a saved document is
    written into a "Saved Documents" sub-folder inside the user's own
    AppData folder (the same place config_manager keeps config.json) -
    NOT next to the app's own installed location, which may be a
    protected folder like Program Files that a normal, non-
    administrator run of the app can't write to. The user can instead
    choose their own preferred folder (gui.py's "Choose Save Folder..."
    menu item, available from the File menu and the Alt-key popup menu,
    or the first-time prompt shown when they first save/export
    something - stored via config_manager.get_save_folder/
    set_save_folder) - once set, EVERY save/export automatically goes
    there instead, until changed again. See get_saved_dir() below for
    the exact fallback logic.
  - Each HTML save is one standalone, self-contained .html file in that
    folder - openable directly in any web browser or HTML viewer, not
    just this app (see _build_viewable_html for how).
  - PDF and Plain Text (.txt) saves are one-way EXPORTS built by
    export_formats.py (see export_document() below) - readable/
    shareable outside this app - e.g. handing a real, readable PDF to
    a sighted person instead of the original scanned/handwritten one.
    Unlike an HTML save, they carry no embedded data this app could
    reload into its own reader, so gui.py opens them with the system's
    own default application for that file type instead. They ARE
    still recorded in the index below (each entry's "format" field
    says which), so they show up in "View Saved Documents" alongside
    HTML saves rather than only being found by browsing the save
    folder by hand.
  - A small central index (name, format, saved file location, original
    PDF path, page range, timestamp) is kept alongside it in that same
    AppData config folder (next to config.json, regardless of where the
    saved documents themselves are written), so the "View Saved
    Documents" list can show every saved document/export at once
    without having to search the filesystem for them.
"""

import html as html_lib
import json
import os
import re
import time

import bookmarks as bookmarks_module
import config_manager

SAVED_SUBFOLDER_NAME = "Saved Documents"
SAVE_FILE_SUFFIX = ".html"

# Marks the embedded data block inside each saved .html file - see
# _build_viewable_html / _extract_embedded_payload.
_DATA_BLOCK_ID = "accessible-pdf-reader-data"


def _index_path() -> str:
    return os.path.join(config_manager.get_config_dir(), "saved_index.json")


def _load_index() -> list:
    path = _index_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save_index(entries: list) -> None:
    with open(_index_path(), "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)


def _sanitize_filename(name: str) -> str:
    """Strip characters that aren't safe in a Windows file name."""
    name = re.sub(r'[\\/:*?"<>|]', "_", name.strip())
    return name or "Untitled document"


def default_save_name(pdf_path: str) -> str:
    """The suggested name for a save dialog: the original PDF's file
    name without its extension."""
    stem, _ext = os.path.splitext(os.path.basename(pdf_path or ""))
    return stem or "Untitled document"


def is_folder_writable(path: str, create_if_missing: bool = True) -> bool:
    """Confirms the current user can actually write into `path`, by
    writing and immediately removing a tiny throwaway file - not just
    checking os.access, which can be wrong on Windows in exactly the
    cases that matter here (e.g. a permission-protected folder, or a
    removable drive that's since been unplugged). Returns False rather
    than raising on any failure, so callers can show a friendly
    message instead of a traceback.

    create_if_missing controls whether a missing folder is created on
    the way to checking it:
      - True (the default) - used right after the user has just
        picked/confirmed a folder themselves (e.g. via the folder
        browse dialog in gui.py's choose_save_folder) - creating it
        there is exactly what they asked for.
      - False - used when re-checking a folder the user chose
        earlier, before reusing it automatically (see get_saved_dir
        below). A folder that's since been deleted should NOT be
        silently recreated out from under the user just because a
        save/export happens to run - that's surprising, and leaves an
        empty folder sitting where they deliberately removed one.
        With create_if_missing=False this correctly reports a missing
        folder as not writable instead, so the caller can ask the
        user to choose a different one."""
    try:
        if create_if_missing:
            os.makedirs(path, exist_ok=True)
        elif not os.path.isdir(path):
            return False
        test_path = os.path.join(path, ".accessible_pdf_reader_write_test.tmp")
        with open(test_path, "w") as f:
            f.write("")
        os.remove(test_path)
        return True
    except OSError:
        return False


def custom_save_folder_missing() -> bool:
    """True if the user previously chose their own save folder (see
    config_manager.get_save_folder/set_save_folder) but that folder no
    longer exists - deleted, moved, or a removable drive unplugged.
    Never creates or touches anything on disk - purely a check, so
    callers (gui.py) can ask the user to choose a new folder BEFORE
    any save/export happens, instead of get_saved_dir silently falling
    back to the app's own default folder with no explanation."""
    custom = config_manager.get_save_folder()
    return bool(custom) and not os.path.isdir(custom)


def get_saved_dir(pdf_path: str = None) -> str:
    """Return (and create if necessary) the folder OCR'd documents are
    saved/exported into.

    If the user has chosen their own preferred folder (see
    config_manager.get_save_folder/set_save_folder - set via gui.py's
    "Choose Save Folder..." menu item, or the first-time prompt shown
    when they first save/export something), that folder is used, and
    this is where it takes effect for every save and export
    automatically. gui.py already validates a folder is writable at
    the moment the user picks it, so this repeats that same check here
    only as a last-resort safety net - if it's no longer usable (e.g.
    the user deleted it, or a removable drive it was on has since been
    unplugged), this falls back to the default below for THIS call
    rather than failing the save outright. Unlike earlier versions of
    this function, it deliberately does NOT recreate a missing custom
    folder here - silently putting an empty folder back exactly where
    the user just deleted one is not what they asked for. gui.py's
    saved_documents.custom_save_folder_missing() / its own
    ensure_save_folder_exists() are what actually ask the user to pick
    a replacement folder, ahead of this function ever being called for
    the save/export itself.

    The default, used when no preference has been set (or the
    preferred folder has become unusable), is a "Saved Documents"
    sub-folder inside the user's own AppData folder (the same place
    config_manager already keeps config.json and this module's own
    saved_index.json) - NOT next to the app's own installed .exe. An
    earlier version of this function used the app's own install
    directory instead, which worked fine when running from source, but
    broke as soon as the app was properly installed via the Windows
    installer into Program Files: Windows protects that folder, so a
    normal (non-administrator) run of the app gets a silent
    PermissionError trying to create or write anything there. AppData is
    always writable by the current user regardless of where the app
    itself is installed, which is exactly why config.json already lives
    there too.

    `pdf_path` is accepted but not used for this - kept so any existing
    caller passing it still works unchanged."""
    custom = config_manager.get_save_folder()
    if custom and is_folder_writable(custom, create_if_missing=False):
        return custom

    folder = os.path.join(config_manager.get_config_dir(), SAVED_SUBFOLDER_NAME)
    os.makedirs(folder, exist_ok=True)
    return folder


def _strip_to_page_content(full_page_html: str) -> str:
    """Reduces one page's FULL stored HTML (built by gui.py's
    build_page_html - a complete <html> document with its own <head>,
    the "Page N" label, and an embedded <script> for this app's own
    in-app keyboard shortcuts) down to just the visible OCR content:
    the page's text/headings/tables/links, with the app-only script and
    duplicate "Page N" label removed.

    This is deliberately independent of gui.py (no import from it) -
    just a plain string transform - so this module has no dependency on
    wx or the rest of the GUI, and stays usable/testable on its own.
    Matches build_page_html's own structure: content always sits between
    <body> and the first <script> tag, preceded by one
    "<p><strong>Page N</strong></p>" label line this strips since the
    combined saved file adds its own page headings instead."""
    match = re.search(r"<body>(.*?)<script", full_page_html, re.DOTALL)
    inner = match.group(1) if match else full_page_html
    inner = re.sub(r"^\s*<p><strong>Page\s+\d+</strong></p>\s*", "", inner, count=1)
    return inner.strip()


def _build_viewable_html(payload: dict) -> str:
    """Builds ONE standalone, self-contained HTML document out of every
    page in `payload["pages"]` - openable directly in any browser or
    HTML viewer, no special software required, with all pages readable
    top to bottom under their own page headings.

    The exact data needed to reopen this losslessly inside the app
    itself (display name, original PDF path, page range, and each
    page's full original HTML - including its own in-app script, which
    is deliberately NOT part of the visible content above) is embedded
    in a <script type="application/json"> block at the end. Browsers
    never execute a script with this type, so it's completely inert for
    anyone just viewing the file - but this app's own
    _extract_embedded_payload can read it straight back out."""
    display_name = payload.get("display_name") or "Untitled document"
    title = html_lib.escape(display_name)

    sections = []
    for page_num in sorted(payload.get("pages", {}).keys()):
        content = _strip_to_page_content(payload["pages"][page_num])
        sections.append(
            f'<section id="page-{page_num}">\n'
            f'<h2 class="visually-hidden">Page {page_num}</h2>\n'
            f'{content}\n</section>'
        )
    body = "\n".join(sections)

    # ensure_ascii=False keeps the OCR'd text itself human-readable if
    # someone opens the file in a plain text editor; "</script" inside
    # any OCR'd page content (e.g. a code listing) is escaped so it can
    # never prematurely close this data block.
    json_blob = json.dumps(payload, ensure_ascii=False)
    json_blob = json_blob.replace("</script", "<\\/script")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
    /* Standard "visually hidden but still screen-reader accessible"
       pattern - keeps each page's "Page N" heading available for a
       screen reader navigating this saved file by headings (so page
       boundaries can still be found that way), without printing
       "Page N" as visible on-screen text for a sighted reader -
       mirrors the app's own choice, while a document is actually
       being read inside AuraReader, to make the page number available
       via the window title bar (Insert+T) rather than as text printed
       on the page itself. */
    .visually-hidden {{
        position: absolute;
        width: 1px; height: 1px;
        margin: -1px; padding: 0; border: 0;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
    }}
</style>
</head>
<body>
<h1>{title}</h1>
{body}
<script type="application/json" id="{_DATA_BLOCK_ID}">
{json_blob}
</script>
</body>
</html>"""


def _extract_embedded_payload(file_html: str) -> dict:
    """The inverse of _build_viewable_html's embedded data block - pulls
    the original payload back out of a saved .html file. Raises
    ValueError if the file doesn't contain a recognizable data block
    (e.g. it's some other, unrelated HTML file)."""
    match = re.search(
        r'<script type="application/json" id="' + re.escape(_DATA_BLOCK_ID) + r'">(.*?)</script>',
        file_html, re.DOTALL,
    )
    if not match:
        raise ValueError("This file doesn't contain AuraReader save data.")
    return json.loads(match.group(1))


def save_document(pdf_path: str, range_from: int, range_to: int, pages_html: dict, display_name: str,
                  bookmarks: list = None) -> str:
    """Writes the OCR'd pages to a standalone .html file in the saved
    sub-folder next to the app itself, and records/updates it in the
    central index. Returns the full path written.

    Saving again under the same name for the same source PDF overwrites
    the previous save (an intentional "update my save" behaviour); the
    same name used for a DIFFERENT source PDF gets a numbered suffix
    instead, so it never clobbers an unrelated document."""
    display_name = (display_name or "").strip() or default_save_name(pdf_path)
    saved_dir = get_saved_dir(pdf_path)
    safe_name = _sanitize_filename(display_name)

    dest = os.path.join(saved_dir, safe_name + SAVE_FILE_SUFFIX)
    existing_paths = {e.get("saved_path") for e in _load_index()}
    counter = 2
    while dest in existing_paths:
        # Same filename already indexed - only reuse it if it's a
        # re-save of the SAME source PDF, otherwise pick a fresh name.
        entries = _load_index()
        match = next((e for e in entries if e.get("saved_path") == dest), None)
        if match and match.get("pdf_path") == pdf_path:
            break
        dest = os.path.join(saved_dir, f"{safe_name} ({counter}){SAVE_FILE_SUFFIX}")
        counter += 1

    payload = {
        "display_name": display_name,
        "pdf_path": pdf_path,
        "range_from": range_from,
        "range_to": range_to,
        "pages": {str(k): v for k, v in pages_html.items()},
        "saved_at": time.time(),
        "bookmarks": bookmarks_module.clean_bookmarks(bookmarks or []),
    }
    with open(dest, "w", encoding="utf-8") as f:
        f.write(_build_viewable_html(payload))

    entries = [e for e in _load_index() if e.get("saved_path") != dest]
    entries.append({
        "display_name": display_name,
        "pdf_path": pdf_path,
        "saved_path": dest,
        "range_from": range_from,
        "range_to": range_to,
        "saved_at": payload["saved_at"],
        "format": "html",
    })
    _save_index(entries)
    return dest


def export_document(pages_html: dict, display_name: str, fmt: str, pdf_path: str = None,
                    bookmarks: list = None) -> str:
    """Exports the given OCR'd pages to a standalone .pdf or .txt file,
    written into the same folder save_document() uses (the user's
    chosen folder if one is set, the default AppData folder otherwise -
    see get_saved_dir()).

    Unlike save_document() (HTML), this is a ONE-WAY export: the file
    itself does not embed the data this app would need to load the
    OCR'd content back into the reader (see save_document's own
    embedded-data-block approach). It IS still recorded in the central
    index, so "View Saved Documents" lists PDF and Plain Text exports
    right alongside HTML saves instead of only showing them if you go
    digging through the save folder by hand - each entry's "format"
    field ("pdf" or "txt", vs. "html" for a real save) is what tells
    gui.py's SavedDocumentsDialog to open a PDF/TXT entry with the
    system's own default application for that file type instead of
    trying to load it back into this app's reader, which only HTML
    saves support.

    fmt must be "pdf", "txt", or "docx" ("docx" covers BOTH a direct
    Word export and "export this PDF/image to Word" - there's no
    separate code path for the latter, since a PDF-sourced and an
    image-sourced document produce the exact same pages_html shape;
    see export_formats.to_docx). Returns the full path written. Raises
    on failure (e.g. reportlab/python-docx missing, disk full) -
    caller should catch and show a friendly error, same as
    save_document()."""
    import export_formats

    display_name = (display_name or "").strip() or default_save_name(pdf_path)
    saved_dir = get_saved_dir(pdf_path)
    safe_name = _sanitize_filename(display_name)
    suffix = {"pdf": ".pdf", "docx": ".docx"}.get(fmt, ".txt")

    dest = os.path.join(saved_dir, safe_name + suffix)
    counter = 2
    while os.path.exists(dest):
        dest = os.path.join(saved_dir, f"{safe_name} ({counter}){suffix}")
        counter += 1

    if fmt == "pdf":
        export_formats.to_accessible_pdf(pages_html, dest, title=display_name, bookmarks=bookmarks)
    elif fmt == "docx":
        export_formats.to_docx(pages_html, dest, title=display_name)
    else:
        with open(dest, "w", encoding="utf-8") as f:
            f.write(export_formats.to_plain_text(pages_html, title=display_name))

    entries = [e for e in _load_index() if e.get("saved_path") != dest]
    entries.append({
        "display_name": display_name,
        "pdf_path": pdf_path,
        "saved_path": dest,
        "range_from": None,
        "range_to": None,
        "saved_at": time.time(),
        "format": fmt,
    })
    _save_index(entries)
    return dest


def export_original_format_pdf(image_paths: list, display_name: str, pdf_path: str = None) -> str:
    """"Original Format" PDF export (see gui.py's
    _ask_pdf_export_mode/_export_original_format_pdf) - a PDF made of
    the actual source page images themselves (see
    export_formats.to_image_pdf), not OCR'd text. Only ever called for
    an image-sourced document; image_paths is that document's current,
    already-refined, already-reordered list of per-page image files
    (self.pdf.paths at the moment of export).

    Otherwise mirrors export_document's own path resolution, naming,
    and indexing exactly - written into the same folder
    (get_saved_dir), the same safe-filename/avoid-overwriting logic
    (_sanitize_filename plus a " (2)", " (3)"... suffix if needed), and
    recorded in the same central index so "View Saved Documents" lists
    it right alongside every other saved/exported file. Uses "pdf" as
    its recorded format, same as an OCR Format PDF export - both are
    equally real, standalone .pdf files opened with the system's
    default PDF viewer from that dialog; nothing about how it's listed
    or reopened from there needs to tell the two apart.

    Returns the full path written. Raises on failure (a corrupt/
    unreadable image, disk full, etc.) - caller is expected to catch
    and show a friendly error, same as export_document()."""
    import export_formats

    display_name = (display_name or "").strip() or default_save_name(pdf_path)
    saved_dir = get_saved_dir(pdf_path)
    safe_name = _sanitize_filename(display_name)

    dest = os.path.join(saved_dir, safe_name + ".pdf")
    counter = 2
    while os.path.exists(dest):
        dest = os.path.join(saved_dir, f"{safe_name} ({counter}).pdf")
        counter += 1

    export_formats.to_image_pdf(image_paths, dest, title=display_name)

    entries = [e for e in _load_index() if e.get("saved_path") != dest]
    entries.append({
        "display_name": display_name,
        "pdf_path": pdf_path,
        "saved_path": dest,
        "range_from": None,
        "range_to": None,
        "saved_at": time.time(),
        "format": "pdf",
    })
    _save_index(entries)
    return dest


def list_saved_documents() -> list:
    """Returns the central index, newest first, silently dropping any
    entry whose saved file has gone missing (e.g. its folder was moved
    or deleted outside the app). Every entry has a "format" field
    ("html", "pdf", or "txt") - entries written before this field
    existed are treated as "html", since that was the only format
    ever added to the index before PDF/TXT exports started being
    recorded too."""
    entries = [e for e in _load_index() if os.path.exists(e.get("saved_path", ""))]
    for e in entries:
        e.setdefault("format", "html")
    entries.sort(key=lambda e: e.get("saved_at", 0), reverse=True)
    return entries


def load_saved_document(saved_path: str) -> dict:
    """Returns the full saved payload (display_name, pdf_path,
    range_from, range_to, pages: {int -> html}), read back out of the
    standalone .html file's embedded data block. Raises on failure
    (missing/corrupt file, or a file without a recognizable data block -
    e.g. someone renamed an unrelated .html file into the saved folder)
    - caller should catch and show a friendly error rather than crash."""
    with open(saved_path, "r", encoding="utf-8") as f:
        file_html = f.read()
    payload = _extract_embedded_payload(file_html)
    payload["pages"] = {int(k): v for k, v in payload.get("pages", {}).items()}
    return payload


def delete_saved_document(saved_path: str) -> None:
    """Removes both the on-disk save file and its index entry."""
    try:
        if saved_path and os.path.exists(saved_path):
            os.remove(saved_path)
    except OSError:
        pass
    entries = [e for e in _load_index() if e.get("saved_path") != saved_path]
    _save_index(entries)
