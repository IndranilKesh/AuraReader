"""
export_formats.py
--------------------
Converts the OCR'd page HTML fragments (the same semantic HTML that
gemini_ocr.py produces and gui.py displays - headings, paragraphs,
tables, lists, and links; see gemini_ocr.OCR_RULES for the exact
vocabulary the model is asked to use) into two shareable export
formats:

  - to_plain_text(...)      Bare, unformatted .txt - no real headings,
                             no real tables, no real links - just
                             readable text, for maximum compatibility
                             with any device or software.

  - to_accessible_pdf(...)  A REAL, selectable-text PDF built with
                             reportlab. See that function's docstring
                             for exactly what "accessible" does and
                             does not mean here.

  - to_docx(...)             A real Word .docx file built with
                             python-docx, using Word's own built-in
                             Heading 1-6 / List Bullet / List Number /
                             table styles - so it opens as a normal,
                             genuinely editable Word document (and
                             feeds Word's own Navigation Pane /
                             Immersive Reader / screen-reader heading
                             navigation), not a formatted-to-look-
                             right image of one. This is also what
                             powers "export a PDF/image-sourced
                             document to Word" - it's the exact same
                             function either way, since both paths
                             produce the same pages_html shape.

  - to_image_pdf(...)        A different kind of PDF entirely - each
                             page is one source image, embedded
                             as-is, with NO OCR text reconstruction at
                             all (see that function's own docstring
                             for exactly when this is the right choice
                             instead of to_accessible_pdf). Doesn't
                             take pages_html like the three above -
                             it takes a plain list of image file
                             paths, since there's no OCR content
                             involved on this path at all.

All three work directly off the same `pages_html` dict already used
everywhere else in this app: {page_number: full_page_html_string},
where full_page_html_string is what gui.py's build_page_html()
produced (a complete <html> document, with the actual OCR content
sitting between <body> and the first <script> tag).

This module has NO import dependency on gui.py or saved_documents.py -
it duplicates the one small HTML-unwrapping step it needs
(_strip_to_page_content) rather than importing it, so it stays usable
and testable completely on its own.
"""

import bookmarks as bookmarks_module
import html as html_lib
import json
import re
from html.parser import HTMLParser


def _strip_to_page_content(full_page_html: str) -> str:
    """Reduces one page's FULL stored HTML down to just the OCR
    content sitting between <body> and the first <script> tag, and
    drops the leading "Page N" label line - mirrors
    saved_documents._strip_to_page_content exactly, duplicated here on
    purpose (see module docstring)."""
    match = re.search(r"<body>(.*?)<script", full_page_html, re.DOTALL)
    inner = match.group(1) if match else full_page_html
    inner = re.sub(r"^\s*<p><strong>Page\s+\d+</strong></p>\s*", "", inner, count=1)
    return inner.strip()


class _BlockParser(HTMLParser):
    """Walks one page's OCR HTML fragment and produces a flat list of
    block dicts, in document order:

      {"type": "heading", "level": 1-6, "runs": [(text, href_or_None), ...]}
      {"type": "paragraph", "runs": [...]}
      {"type": "list", "ordered": bool, "items": [runs, ...]}
      {"type": "table", "rows": [[cell_runs, ...], ...]}

    "runs" is a list of (text, href_or_None) pieces, so a run of plain
    text sitting next to a hyperlink can both be represented - every
    export format below renders this the same way: link runs just
    carry an extra href alongside their text.

    Primarily built around the tag vocabulary gemini_ocr.py's
    OCR_RULES asks the model to produce (h1-h6, p, ul/ol/li,
    table/tr/th/td, a) - but, importantly, NEVER silently drops text
    that falls outside that vocabulary. An earlier version of this
    parser only ever captured text sitting directly inside one of
    those specific containers - any text a model put elsewhere (a
    stray line right after a heading with no wrapping <p>, text
    inside a <div> or <span>, standalone <b>/<i>/<em> text, text
    after a <br>) was silently discarded entirely during export, even
    though the SAME page displayed that text completely normally in
    the live reading pane, since a real browser renders any valid
    HTML rather than working from a fixed tag whitelist. That mismatch
    - content visible while reading, missing once saved/exported - is
    exactly what this rewrite fixes: any text encountered while not
    inside a recognized block container is now captured into an
    IMPLICIT paragraph instead (see _open_implicit_paragraph /
    _flush_implicit_paragraph), flushed as an ordinary paragraph block
    the moment a real block-level tag starts or the document ends.
    Common inline/wrapper tags the model might still use despite the
    prompt's instructions (div, span, b, i, strong, em, font, br) are
    treated as transparent - their own text still gets captured,
    exactly like any other stray text - rather than as another reason
    to drop content.
    """

    _HEADING_TAGS = {f"h{i}": i for i in range(1, 7)}
    _BLOCK_LEVEL_TAGS = _HEADING_TAGS.keys() | {"p", "ul", "ol", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self._stack = []
        self._current_runs = None
        self._in_implicit_paragraph = False
        self._current_href = None
        self._list_stack = []   # stack of (ordered: bool, items: list)
        self._table_stack = []  # stack of {"rows": [...]} in progress
        self._row = None
        self._cell_runs = None

    def _flush_implicit_paragraph(self):
        """If stray text (outside any recognized container) has been
        accumulating into an implicit paragraph, emits it as a real
        paragraph block now and clears that state. Called right before
        starting any new block-level tag, and once more at the very
        end of parsing (see close()), so nothing accumulated is ever
        left stranded and lost."""
        if self._in_implicit_paragraph:
            if self._current_runs:
                self.blocks.append({"type": "paragraph", "runs": self._current_runs})
            self._current_runs = None
            self._in_implicit_paragraph = False

    def _emit_text(self, text):
        if not text:
            return
        if self._current_runs is None:
            # Not inside any recognized text container right now (a
            # heading/paragraph/list-item/table-cell) - rather than
            # dropping this text, start capturing it as an implicit
            # paragraph so it's never silently lost. Whitespace-only
            # text between real tags (typical HTML source formatting)
            # is skipped so it doesn't spawn a pointless empty
            # implicit paragraph of its own.
            if not text.strip():
                return
            self._current_runs = []
            self._in_implicit_paragraph = True
        self._current_runs.append((text, self._current_href))

    def handle_starttag(self, tag, attrs):
        self._stack.append(tag)
        if tag in self._BLOCK_LEVEL_TAGS:
            self._flush_implicit_paragraph()
        if tag in self._HEADING_TAGS or tag == "p":
            self._current_runs = []
        elif tag == "a":
            self._current_href = dict(attrs).get("href")
        elif tag in ("ul", "ol"):
            self._list_stack.append((tag == "ol", []))
        elif tag == "li":
            self._current_runs = []
        elif tag == "table":
            self._table_stack.append({"rows": []})
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell_runs = []
            self._current_runs = self._cell_runs
        elif tag == "br" and self._current_runs is not None:
            # A line break WITHIN whatever text container is currently
            # open (a paragraph, an implicit paragraph, a table cell,
            # etc.) - represented as a space so the text on either
            # side of it doesn't get jammed together with no
            # separator at all once runs are joined back into a
            # string, without treating <br> as its own separate block.
            self._current_runs.append((" ", None))
        # Any other tag not specifically handled above (div, span, b,
        # i, strong, em, font, etc.) is deliberately transparent: its
        # own text still reaches _emit_text normally (via an implicit
        # paragraph if nothing else is currently open), it just isn't
        # treated as a block boundary or given any special structure
        # of its own.

    def handle_endtag(self, tag):
        if tag in self._HEADING_TAGS:
            self.blocks.append({"type": "heading", "level": self._HEADING_TAGS[tag], "runs": self._current_runs or []})
            self._current_runs = None
        elif tag == "p":
            if self._current_runs:
                self.blocks.append({"type": "paragraph", "runs": self._current_runs})
            self._current_runs = None
        elif tag == "a":
            self._current_href = None
        elif tag == "li":
            if self._list_stack:
                self._list_stack[-1][1].append(self._current_runs or [])
            self._current_runs = None
        elif tag in ("ul", "ol"):
            if self._list_stack:
                ordered, items = self._list_stack.pop()
                self.blocks.append({"type": "list", "ordered": ordered, "items": items})
        elif tag in ("td", "th"):
            if self._row is not None:
                self._row.append(self._cell_runs or [])
            self._cell_runs = None
            self._current_runs = None
        elif tag == "tr":
            if self._table_stack and self._row is not None:
                self._table_stack[-1]["rows"].append(self._row)
            self._row = None
        elif tag == "table":
            if self._table_stack:
                table = self._table_stack.pop()
                self.blocks.append({"type": "table", "rows": table["rows"]})

        # Tolerate unclosed/mismatched tags (rare, but OCR output isn't
        # guaranteed perfectly well-formed) by just popping our own
        # bookkeeping stack back to this tag if it's present.
        while self._stack and self._stack[-1] != tag:
            self._stack.pop()
        if self._stack:
            self._stack.pop()

    def handle_data(self, data):
        self._emit_text(data)

    def close(self):
        # Catches any stray text that was still accumulating in an
        # implicit paragraph when the fragment simply ended (no more
        # tags left to trigger the usual flush-before-next-block-tag
        # path in handle_starttag) - without this, trailing loose text
        # at the very end of a page would be the one case still
        # silently lost.
        self._flush_implicit_paragraph()
        super().close()


def _extract_blocks(fragment_html: str) -> list:
    parser = _BlockParser()
    parser.feed(fragment_html)
    parser.close()
    return parser.blocks


def _runs_to_plain(runs) -> str:
    parts = []
    for text, href in runs:
        text = (text or "").strip()
        if not text:
            continue
        parts.append(f"{text} ({href})" if href else text)
    return " ".join(parts).strip()


# ----------------------------------------------------------- plain text

def to_plain_text(pages_html: dict, title: str = "") -> str:
    """Bare .txt export: readable on any device or software, but with
    no formatting preserved at all - no real headings, no real tables,
    links shown inline as 'text (url)'."""
    lines = []
    if title:
        lines.append(title)
        lines.append("=" * len(title))
        lines.append("")

    for page_num in sorted(pages_html.keys()):
        lines.append(f"--- Page {page_num} ---")
        lines.append("")
        for block in _extract_blocks(_strip_to_page_content(pages_html[page_num])):
            if block["type"] in ("heading", "paragraph"):
                text = _runs_to_plain(block["runs"])
                if text:
                    lines.append(text)
                    lines.append("")
            elif block["type"] == "list":
                for i, item_runs in enumerate(block["items"], start=1):
                    text = _runs_to_plain(item_runs)
                    if text:
                        prefix = f"{i}." if block["ordered"] else "-"
                        lines.append(f"{prefix} {text}")
                lines.append("")
            elif block["type"] == "table":
                for row in block["rows"]:
                    cells = [_runs_to_plain(c) for c in row]
                    lines.append(" | ".join(cells))
                lines.append("")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


# --------------------------------------------------------- accessible pdf

def _runs_to_reportlab_markup(runs) -> str:
    """Builds reportlab's Paragraph mini-markup text: escapes plain
    text, and wraps link runs in reportlab's own <a href="..."> tag,
    which reportlab renders as a real, clickable PDF link annotation
    (not just blue underlined text)."""
    parts = []
    for text, href in runs:
        text = (text or "").strip()
        if not text:
            continue
        escaped = html_lib.escape(text)
        if href:
            safe_href = html_lib.escape(href, quote=True)
            parts.append(f'<a href="{safe_href}" color="blue"><u>{escaped}</u></a>')
        else:
            parts.append(escaped)
    return " ".join(parts).strip()


def to_accessible_pdf(pages_html: dict, output_path: str, title: str = "Document", bookmarks: list = None) -> None:
    """
    Builds a REAL, selectable-text PDF from the OCR'd pages, meant to
    be shared with sighted readers (or opened in any PDF-capable
    screen reader) INSTEAD of the original scanned/handwritten PDF -
    which is just a picture of pixels and has no real text in it at
    all.

    What this concretely gives you, compared to the original scan:
      - Genuine selectable, copyable, searchable text - by far the
        single biggest accessibility win over a scanned image PDF.
      - Headings shown in a clear visual hierarchy AND added as real
        PDF bookmarks (the outline/"table of contents" panel present
        in every PDF reader), giving heading-level jump navigation -
        the closest practical equivalent, inside a PDF reader, to
        NVDA's own "H" browse-mode command in this app's WebView.
      - Tables drawn as real PDF tables (rows and columns), not
        flattened into run-on text.
      - Real, clickable PDF link annotations for every link that was
        recovered on the page.

    Honest limitation: this is NOT a formally "tagged" PDF/UA document
    (the ISO accessibility standard, which requires marking every
    element in the PDF's own internal structure tree). Producing a
    true PDF/UA file needs tooling well beyond what's practical to add
    here. What's built below is a large, practical accessibility
    improvement over the original scanned PDF - not a substitute for
    full PDF/UA tagging if that is a hard requirement for your use
    case.

    Raises on failure (e.g. reportlab missing, disk full) - the caller
    is expected to catch and show a friendly error, the same as every
    other save/export path in this app.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import (
        Flowable, ListFlowable, ListItem, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    styles = getSampleStyleSheet()
    heading_styles = {
        1: styles["Heading1"], 2: styles["Heading2"], 3: styles["Heading3"],
        4: styles["Heading4"], 5: styles["Heading4"], 6: styles["Heading4"],
    }
    body_style = styles["Normal"]

    class _BookmarkAnchor(Flowable):
        """A zero-height, invisible flowable that draws nothing at
        all on the page - it exists purely so _after_flowable (below)
        can drop a PDF outline/bookmark entry at this position, giving
        a PDF reader's bookmark panel page-level jump navigation
        WITHOUT "Page N" being printed as visible, readable text on
        the page itself. Actual page separation is already handled by
        a real PageBreak() between pages (see the main loop below) -
        this only adds the bookmark, not any visual page marker."""
        def __init__(self, title: str):
            super().__init__()
            self.title = title
            self.width = 0
            self.height = 0

        def wrap(self, availWidth, availHeight):
            return (0, 0)

        def draw(self):
            pass

    story = []
    if title:
        story.append(Paragraph(html_lib.escape(title), styles["Title"]))
        story.append(Spacer(1, 0.25 * inch))

    # PageBreak() before every source page except the first is what
    # keeps each ORIGINAL page (each source image, or each PDF page)
    # on its own physical output page. Without this, reportlab's
    # SimpleDocTemplate only starts a new physical page once the
    # current one genuinely runs out of vertical space - it has no
    # idea "Page 2" here is supposed to be a distinct page rather than
    # a continuation of "Page 1"'s content, so a short page (e.g. one
    # photographed image with only a couple of lines of text) would
    # otherwise just flow straight onto the same physical PDF page as
    # whatever came before it, visually merging the two source pages'
    # content together with nothing but the "Page N" heading marker
    # between them.
    sorted_page_nums = sorted(pages_html.keys())
    for i, page_num in enumerate(sorted_page_nums):
        if i > 0:
            story.append(PageBreak())
        story.append(_BookmarkAnchor(f"Page {page_num}"))
        for block in _extract_blocks(_strip_to_page_content(pages_html[page_num])):
            if block["type"] == "heading":
                text = _runs_to_reportlab_markup(block["runs"])
                if text:
                    style = heading_styles.get(block["level"], styles["Heading4"])
                    story.append(Paragraph(text, style))
            elif block["type"] == "paragraph":
                text = _runs_to_reportlab_markup(block["runs"])
                if text:
                    story.append(Paragraph(text, body_style))
                    story.append(Spacer(1, 0.08 * inch))
            elif block["type"] == "list":
                items = []
                for item_runs in block["items"]:
                    text = _runs_to_reportlab_markup(item_runs)
                    if text:
                        items.append(ListItem(Paragraph(text, body_style)))
                if items:
                    story.append(ListFlowable(items, bulletType="1" if block["ordered"] else "bullet"))
                    story.append(Spacer(1, 0.08 * inch))
            elif block["type"] == "table":
                rows = block["rows"]
                if not rows:
                    continue
                try:
                    num_cols = max(len(row) for row in rows)
                    if num_cols == 0:
                        continue

                    # Matches leftMargin/rightMargin on the
                    # SimpleDocTemplate created below - available
                    # width is the page's actual usable content width,
                    # not the page's raw width. Dividing this evenly
                    # across every column and passing the result as an
                    # explicit colWidths list is what actually fixes
                    # the crash this replaced: reportlab's own
                    # automatic column-sizing has no reliable way to
                    # shrink a very wide table (real scanned tables
                    # have had 20+ columns) down to fit the page on
                    # its own, and past a certain point it hands a
                    # cell a NEGATIVE available width once its
                    # own left+right padding alone exceeds
                    # the space that column has left - explicitly
                    # constraining every column to a valid, positive
                    # width up front means that can no longer happen,
                    # regardless of how many columns a table has.
                    available_width = LETTER[0] - 1.5 * inch
                    col_width = available_width / num_cols
                    col_widths = [col_width] * num_cols

                    # A wide table's cells would otherwise still use
                    # the same body-text font size as normal paragraph
                    # text, which stops being legible/practical well
                    # before 20 columns' worth of squeezing - a
                    # smaller font at least keeps a very wide table
                    # readable rather than reduced to a few illegible
                    # characters per cell. Normal-width tables (a
                    # handful of columns) are untouched by this at all.
                    if num_cols > 6:
                        cell_style = body_style.clone(
                            f"TableCell{num_cols}",
                            fontSize=max(6, 9 - (num_cols - 6) * 0.3),
                            leading=max(7, 11 - (num_cols - 6) * 0.3),
                        )
                    else:
                        cell_style = body_style

                    data = [
                        [Paragraph(_runs_to_reportlab_markup(cell) or " ", cell_style) for cell in row]
                        for row in rows
                    ]
                    tbl = Table(data, colWidths=col_widths, hAlign="LEFT")
                    tbl.setStyle(TableStyle([
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ]))
                    story.append(tbl)
                    story.append(Spacer(1, 0.12 * inch))
                except Exception:
                    # Safety net: even with explicit colWidths, an
                    # unusual table shape could still trip up reportlab
                    # in some way this hasn't anticipated. Rather than
                    # let one bad table crash the ENTIRE document's
                    # export (losing every other page's content along
                    # with it, which is what used to happen), fall back
                    # to a plain-text rendering of that one table -
                    # every row's cells joined with " | " as an ordinary
                    # paragraph - so the information is still present
                    # in the export even if it isn't a real PDF table.
                    for row in rows:
                        row_text = " | ".join(_runs_to_reportlab_markup(cell) for cell in row)
                        if row_text:
                            story.append(Paragraph(row_text, body_style))
                    story.append(Spacer(1, 0.12 * inch))

    doc = SimpleDocTemplate(
        output_path, pagesize=LETTER,
        title=title, author="AuraReader (OCR export)",
        topMargin=0.75 * inch, bottomMargin=0.75 * inch,
        leftMargin=0.75 * inch, rightMargin=0.75 * inch,
    )

    # Adds a real PDF outline/bookmark entry for every heading-styled
    # paragraph AND every _BookmarkAnchor (one per source page - see
    # the main loop above) as it's rendered, so a PDF reader's
    # bookmark/outline panel gives both heading-level AND page-level
    # jump navigation, entirely independent of whatever text is or
    # isn't visibly printed on the page itself. reportlab's
    # SimpleDocTemplate calls doc.afterFlowable(flowable) once per
    # flowable as it's drawn, which is the documented hook for exactly
    # this ("adding outline entries as you build" - see reportlab's
    # own userguide, section on tables of contents/bookmarks).
    #
    # reportlab's addOutlineEntry refuses to jump more than one level
    # deeper than the current one at a time (e.g. straight from a
    # level-0 title to a level-2 heading raises ValueError) - but
    # OCR'd content has no such guarantee: a page can open on an <h3>,
    # or jump straight from <h1> to <h3>. Rather than trust the raw
    # heading level, each bookmark's level is clamped to at most one
    # deeper than the previous bookmark's, which keeps the hierarchy
    # reportlab requires while still nesting everything as deeply as
    # the source headings intended whenever that's actually possible.
    # _BookmarkAnchor entries are always requested at level 1 (between
    # the document title at 0 and OCR'd headings at 2+), same as the
    # visible "Page N" heading this replaced used to sit at.
    desired_level = {styles["Title"].name: 0}
    desired_level.update({s.name: lvl + 1 for lvl, s in heading_styles.items()})
    state = {"n": 0, "current_level": -1}

    def _after_flowable(flowable):
        if isinstance(flowable, _BookmarkAnchor):
            wanted, text = 1, flowable.title
        elif isinstance(flowable, Paragraph):
            wanted = desired_level.get(getattr(flowable.style, "name", ""))
            if wanted is None:
                return
            text = flowable.getPlainText()
        else:
            return
        if not text:
            return
        actual_level = min(wanted, state["current_level"] + 1)
        state["current_level"] = actual_level
        state["n"] += 1
        key = f"bm{state['n']}"
        doc.canv.bookmarkPage(key)
        doc.canv.addOutlineEntry(text, key, level=actual_level, closed=False)

    doc.afterFlowable = _after_flowable
    doc.build(story)

    _embed_pages_payload(output_path, pages_html, title, bookmarks)


def _embed_pages_payload(pdf_path: str, pages_html: dict, title: str, bookmarks: list = None) -> None:
    """Embeds the exact pages_html this PDF was just built from as a
    hidden attached file inside the PDF itself (PyMuPDF's embedded-file
    support - the same mechanism a PDF uses for a genuine file
    attachment, just never shown anywhere in a normal PDF reader's UI
    since nothing points a reader at it). This is what lets THIS
    SPECIFIC PDF be recognized and reopened directly by AuraReader
    later - no re-OCR, and every original heading/list/table/link
    intact exactly as first produced - whether that's the same
    computer re-opening it or a completely different one this exact
    file was sent to (see pdf_processor.try_load_aurareader_payload,
    which reads this back out, and gui.py's
    _open_aurareader_pdf_payload, which is what actually does the
    loading). Purely additive: doesn't change how the PDF looks,
    prints, or behaves in any other PDF reader, which simply has
    nothing that would ever surface this attachment to begin with.

    Best-effort: if this fails for any reason (a locked file, a
    PyMuPDF version without embedded-file support, etc.), the PDF
    itself has already been successfully built and saved by the time
    this runs - a failure here just means this ONE file won't be
    self-recognized later, falling back to being read/OCR'd like any
    ordinary PDF, which is never worse than what happened before this
    feature existed at all."""
    try:
        import fitz
        from pdf_processor import AURAREADER_PDF_PAYLOAD_NAME

        payload = {
            "title": title,
            "pages": {str(k): v for k, v in pages_html.items()},
            # Bookmarks travel with the file so a recipient gets them too
            # (see bookmarks.py).
            "bookmarks": bookmarks_module.clean_bookmarks(bookmarks or []),
        }
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        doc = fitz.open(pdf_path)
        try:
            doc.embfile_add(
                AURAREADER_PDF_PAYLOAD_NAME, blob,
                filename="aurareader-data.json",
                desc="AuraReader OCR data - lets this PDF be reopened without re-OCR",
            )
            doc.saveIncr()
        finally:
            doc.close()
    except Exception:
        pass


# --------------------------------------------------------------- docx

def _add_docx_runs(paragraph, runs) -> bool:
    """Adds each (text, href_or_None) run to `paragraph` - a plain
    text run is added normally via paragraph.add_run(); a link run is
    added as a real, clickable Word hyperlink (blue + underlined),
    using python-docx's own documented low-level technique for this
    (there is no high-level paragraph.add_hyperlink() helper in
    python-docx as of this writing). Returns True if anything was
    actually added, so callers can tell an empty block apart from one
    that legitimately had no text."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    added_any = False
    for text, href in runs:
        text = (text or "").strip()
        if not text:
            continue
        added_any = True

        if not href:
            paragraph.add_run(text)
            continue

        part = paragraph.part
        r_id = part.relate_to(
            href,
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
            is_external=True,
        )

        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), r_id)

        run_element = OxmlElement("w:r")
        run_props = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "0563C1")
        underline = OxmlElement("w:u")
        underline.set(qn("w:val"), "single")
        run_props.append(color)
        run_props.append(underline)
        run_element.append(run_props)

        text_element = OxmlElement("w:t")
        text_element.set(qn("xml:space"), "preserve")
        text_element.text = text
        run_element.append(text_element)

        hyperlink.append(run_element)
        paragraph._p.append(hyperlink)

    return added_any


def to_docx(pages_html: dict, output_path: str, title: str = "Document") -> None:
    """
    Builds a real, editable Microsoft Word (.docx) file from the OCR'd
    pages - used both for a direct "export as Word" and for "export
    this PDF/image to Word" (there's no distinction to make here: both
    just hand this function whatever pages_html already contains).

    Uses python-docx's built-in style names ("Heading 1".."Heading 6",
    "List Bullet", "List Number", "Table Grid") rather than hand-rolled
    manual formatting (bold/font-size runs), so:
      - Word's own Navigation Pane (View > Navigation Pane) gets real
        heading-level jump navigation, the same practical benefit
        to_accessible_pdf's PDF bookmarks give a PDF reader.
      - A screen reader reading the .docx in Word announces "Heading
        1", "Heading 2", etc. and genuine list/table structure,
        instead of just differently-sized plain text.
      - The document stays a NORMAL, freely editable Word file -
        someone can open it and immediately start correcting a
        misread word or tweaking formatting, the same as any other
        Word document, which is the whole point of exporting to .docx
        specifically instead of only offering PDF/plain text.

    Raises on failure (e.g. python-docx not installed, disk full) -
    caller is expected to catch and show a friendly error, same as
    every other save/export path in this app.
    """
    from docx import Document

    document = Document()

    if title:
        document.add_heading(title, level=0)

    # python-docx's built-in "Heading 4"/"Heading 5"/"Heading 6" styles
    # exist in every default Word template, so - unlike
    # to_accessible_pdf, which has to fall back <h5>/<h6> onto its own
    # Heading4 reportlab style - h4/h5/h6 map onto their own real Word
    # heading styles here.
    HEADING_STYLES = {1: "Heading 1", 2: "Heading 2", 3: "Heading 3",
                       4: "Heading 4", 5: "Heading 5", 6: "Heading 6"}

    for page_num in sorted(pages_html.keys()):
        document.add_heading(f"Page {page_num}", level=1)
        for block in _extract_blocks(_strip_to_page_content(pages_html[page_num])):
            if block["type"] == "heading":
                style = HEADING_STYLES.get(block["level"], "Heading 6")
                p = document.add_paragraph(style=style)
                _add_docx_runs(p, block["runs"])
            elif block["type"] == "paragraph":
                p = document.add_paragraph()
                _add_docx_runs(p, block["runs"])
            elif block["type"] == "list":
                style = "List Number" if block["ordered"] else "List Bullet"
                for item_runs in block["items"]:
                    p = document.add_paragraph(style=style)
                    _add_docx_runs(p, item_runs)
            elif block["type"] == "table":
                rows = block["rows"]
                if not rows:
                    continue
                n_cols = max(len(r) for r in rows)
                table = document.add_table(rows=0, cols=n_cols)
                table.style = "Table Grid"
                for row_runs in rows:
                    row_cells = table.add_row().cells
                    for i in range(n_cols):
                        cell_runs = row_runs[i] if i < len(row_runs) else []
                        p = row_cells[i].paragraphs[0]
                        _add_docx_runs(p, cell_runs)
        document.add_page_break()

    document.core_properties.title = title
    document.core_properties.author = "AuraReader (OCR export)"
    document.save(output_path)


def to_image_pdf(image_paths: list, output_path: str, title: str = "") -> None:
    """Builds the "Original PDF": every page is one picture, embedded
    exactly as given - the real page with its logos, signatures,
    stamps and pictures - with NO OCR text. image_paths must already be
    the cleaned pages (see image_refine.prepare_original_pages: cut out
    of the background, straightened, upright, lighting evened out,
    sharpened); this function does no image correction of its own.

    Page size: a page whose proportions are within about 8 percent of
    A4 (either orientation) becomes a true A4 page with the picture
    fitted inside it, which is what an office printer, a PDF viewer's
    "fit page" and a recipient expect of a professional document. Any
    other shape (a receipt, a card, a wide table) keeps its own
    proportions, scaled so the longer side is 11 inches, rather than
    being padded with blank margins.

    JPEG pages are embedded as the original JPEG data, not re-encoded,
    so the file stays small and the quality chosen upstream is exactly
    what ends up in the PDF.

    Raises on failure (unreadable image, disk full...) - caller (see
    saved_documents.export_original_format_pdf) shows a friendly error."""
    import fitz
    from PIL import Image

    A4_W, A4_H = 595.28, 841.89          # points
    A4_RATIO = A4_H / A4_W               # 1.414
    SNAP = 0.08
    MAX_INCHES, PT_PER_INCH = 11.0, 72

    doc = fitz.open()
    try:
        for path in image_paths:
            with Image.open(path) as img:
                w_px, h_px = img.size
            portrait = h_px >= w_px
            ratio = (h_px / w_px) if portrait else (w_px / h_px)

            if abs(ratio - A4_RATIO) / A4_RATIO <= SNAP:
                pw, ph = (A4_W, A4_H) if portrait else (A4_H, A4_W)
            else:
                scale = (MAX_INCHES * PT_PER_INCH) / max(w_px, h_px, 1)
                pw, ph = w_px * scale, h_px * scale

            page = doc.new_page(width=pw, height=ph)
            fit = min(pw / w_px, ph / h_px)          # fit inside, keep proportions
            iw, ih = w_px * fit, h_px * fit
            left, top = (pw - iw) / 2, (ph - ih) / 2
            page.insert_image(fitz.Rect(left, top, left + iw, top + ih), filename=path)

        metadata = {"producer": "AuraReader", "creator": "AuraReader"}
        if title:
            metadata["title"] = title
        doc.set_metadata(metadata)
        doc.save(output_path, deflate=True)
    finally:
        doc.close()
