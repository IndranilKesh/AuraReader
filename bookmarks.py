"""
bookmarks.py
------------
Bookmarks for documents AuraReader can reopen (AuraReader 1.2): an HTML save
and a PDF exported in OCR format. Both already carry a hidden JSON payload
with the OCR'd pages, so the bookmarks travel inside that same payload under
the key "bookmarks". Anyone who receives the file and opens it in AuraReader
therefore gets every bookmark the sender made.

(Word and plain-text exports cannot be reopened in AuraReader at all, so they
carry no bookmarks.)

A bookmark is a plain dict:
    {"id": str, "name": str, "page": int, "offset": int, "context": str, "created": float}
- page    the document's real page number
- offset  how many characters of text come before the reading position,
          counted from the start of that page (see arCaretInfo in gui.py)
- context the few words at the position - shown in the list and used if a
          page's text ever differs slightly

No wx here, so this module can be tested on its own.
"""

import json
import os
import re
import time
import uuid

MAX_NAME_LENGTH = 120
MAX_CONTEXT_LENGTH = 80


def new_bookmark(name: str, page: int, offset: int, context: str = "") -> dict:
    name = re.sub(r"\s+", " ", name or "").strip()[:MAX_NAME_LENGTH] or f"Page {int(page)}"
    return {
        "id": uuid.uuid4().hex,
        "name": name,
        "page": int(page),
        "offset": max(0, int(offset)),
        "context": re.sub(r"\s+", " ", context or "").strip()[:MAX_CONTEXT_LENGTH],
        "created": time.time(),
    }


def clean_bookmarks(raw) -> list:
    """Takes whatever was read from a file and returns only well-formed
    bookmarks, sorted in reading order. A damaged entry is dropped, never an
    error - a file from someone else must always still open."""
    result, seen = [], set()
    if not isinstance(raw, list):
        return result
    for item in raw:
        try:
            if not isinstance(item, dict):
                continue
            page = int(item["page"])
            offset = max(0, int(item.get("offset", 0)))
            bid = str(item.get("id") or uuid.uuid4().hex)
            if bid in seen:
                bid = uuid.uuid4().hex
            seen.add(bid)
            name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()[:MAX_NAME_LENGTH] or f"Page {page}"
            result.append({
                "id": bid,
                "name": name,
                "page": page,
                "offset": offset,
                "context": re.sub(r"\s+", " ", str(item.get("context") or "")).strip()[:MAX_CONTEXT_LENGTH],
                "created": float(item.get("created") or 0.0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    result.sort(key=lambda b: (b["page"], b["offset"], b["created"]))
    return result


def sorted_bookmarks(items: list) -> list:
    return sorted(items, key=lambda b: (b["page"], b["offset"], b["created"]))


def neighbour(items: list, page: int, offset: int, direction: int):
    """The next (direction > 0) or previous (direction < 0) bookmark relative
    to a reading position. Returns (bookmark, its 1-based place in reading
    order, how many bookmarks there are), or None if there is none that way.
    A bookmark at exactly this position is skipped, so pressing Next right
    after jumping to a bookmark moves on to the following one."""
    ordered = sorted_bookmarks(items)
    here = (int(page), int(offset))
    if direction > 0:
        for i, b in enumerate(ordered):
            if (b["page"], b["offset"]) > here:
                return b, i + 1, len(ordered)
    else:
        for i in range(len(ordered) - 1, -1, -1):
            if (ordered[i]["page"], ordered[i]["offset"]) < here:
                return ordered[i], i + 1, len(ordered)
    return None


def describe(bm: dict) -> str:
    """One line for a list: name, page and (if known) the words at the spot."""
    text = f'{bm["name"]}, page {bm["page"]}'
    if bm.get("context"):
        text += f', "{bm["context"][:50].rstrip()}"'
    return text


# ----------------------------------------------------------------- saving

def save_to_pdf(path: str, bookmarks: list) -> None:
    """Rewrites the bookmarks inside an AuraReader PDF's hidden data file.
    The visible PDF is not touched. Raises if the file is not an AuraReader
    PDF, is read-only, or is locked by another program."""
    import fitz
    from pdf_processor import AURAREADER_PDF_PAYLOAD_NAME

    doc = fitz.open(path)
    try:
        if AURAREADER_PDF_PAYLOAD_NAME not in doc.embfile_names():
            raise ValueError("This PDF has no AuraReader data to add bookmarks to.")
        payload = json.loads(doc.embfile_get(AURAREADER_PDF_PAYLOAD_NAME).decode("utf-8"))
        payload["bookmarks"] = clean_bookmarks(bookmarks)
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # Replace the data file (delete + add behaves the same in every
        # PyMuPDF version; embfile_upd with raw bytes fails in some).
        doc.embfile_del(AURAREADER_PDF_PAYLOAD_NAME)
        doc.embfile_add(
            AURAREADER_PDF_PAYLOAD_NAME, blob,
            filename="aurareader-data.json",
            desc="AuraReader OCR data - lets this PDF be reopened without re-OCR",
        )
        doc.saveIncr()
    finally:
        doc.close()


def save_to_html(path: str, bookmarks: list) -> None:
    """Rewrites the bookmarks inside an AuraReader HTML save. The whole file
    is written to a temporary name first and then swapped in, so a failure can
    never leave a half-written save."""
    import saved_documents

    with open(path, "r", encoding="utf-8") as f:
        payload = saved_documents._extract_embedded_payload(f.read())
    payload["bookmarks"] = clean_bookmarks(bookmarks)
    text = saved_documents._build_viewable_html(
        {**payload, "pages": {int(k): v for k, v in payload.get("pages", {}).items()}})
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def save_to_file(path: str, fmt: str, bookmarks: list) -> None:
    if fmt == "pdf":
        save_to_pdf(path, bookmarks)
    elif fmt == "html":
        save_to_html(path, bookmarks)
    else:
        raise ValueError("Only AuraReader HTML saves and OCR-format PDFs can hold bookmarks.")
