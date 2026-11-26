# AuraReader (for NVDA / Windows)

A free, serverless, OCR-based PDF reader built for blind and low-vision users.
It uses the Gemini API to OCR scanned, printed, or handwritten PDF pages into
clean semantic HTML (headings, paragraphs, tables, lists), and displays each
page in an embedded browser control so NVDA's native browse-mode commands
work out of the box.

## How it meets your requirements

| Requirement | How it's done |
|---|---|
| OCR-based, handles scanned + handwritten PDFs | Each page is rendered to an image and sent to Gemini's vision model, which handles both printed and handwritten text |
| Same structure as the source (headings, paragraphs, tables, links) | Gemini is prompted to return semantic HTML; real hyperlink URLs are pulled separately from the PDF itself (see limitation below) and appended as clickable links |
| Click a link to open it | Links open in your default web browser (clicking inside the app doesn't lose your OCR'd page) |
| Fully NVDA comfortable | Content renders in a real WebView (Edge) control, so NVDA's browse mode - H (headings), T (tables), K (links), arrow/word/character reading - works natively |
| Runs on your Gemini API key | You paste your own key in on first run; nothing goes through any server of mine |
| Free / no server | Pure local Windows desktop app; the only network calls are your machine talking directly to Google's Gemini API |
| From/To page range + "OCR Entire Document" | Implemented exactly as described |
| Page-by-page results, not held until the end | Pages are OCR'd sequentially in a background thread; each page is announced and made available the moment it's ready |
| Ctrl+Page Up / Ctrl+Page Down (previous/next), Ctrl+Shift+Page Up/Down (first/last of range), F8 (go to a specific page), Ctrl+Shift+F (find a word/phrase), Ctrl+W (close document), Ctrl+S (save/export document) | Implemented as shortcuts once a range has started processing |
| Choose where OCR'd documents get saved | "Choose Save Folder..." (File menu, popup menu, or the Save/Export dialog's "Change Folder..." button) lets you pick any folder; every save/export from then on automatically goes there instead of the default AppData location, until you change it again |
| Save/export in your preferred format | The Save/Export dialog (Ctrl+S, or "Save/Export Document...") offers HTML (reopenable in this app), PDF (a real, selectable-text, shareable file), or Plain Text (.txt) |
| Share an accessible copy of a scanned/handwritten PDF | The PDF export is built from the OCR'd content, not a picture of the original - see "Sharing an accessible PDF" below |

## One important limitation to know about

OCR reads pixels, not URLs - a scanned image of a link has no clickable
address embedded in it. So:
- For **digital PDFs that already contain real hyperlink annotations**,
  this app extracts those actual links from the PDF and lists them in a
  "Links on this page" section so NVDA users can Tab/press K to reach and
  activate them.
- For a **purely scanned/handwritten page with no underlying link data**,
  there is no URL to recover, and Gemini is instructed not to invent one.

## Setup (Windows)

1. Install Python 3.10+ from python.org (check "Add to PATH" during install).
2. Install the **Microsoft Edge WebView2 Runtime** if it isn't already on
   your machine (it usually is on modern Windows 10/11):
   https://developer.microsoft.com/microsoft-edge/webview2/
3. Open a command prompt in this folder and run:
   ```
   pip install -r requirements.txt
   ```
4. Get a free Gemini API key from Google AI Studio: https://aistudio.google.com/apikey
5. Run the app:
   ```
   python main.py
   ```
   On first launch it will ask for your Gemini API key and save it locally
   in `%APPDATA%\AccessiblePDFReader\config.json`.

## Optional: enable direct NVDA speech (recommended)

By default, status updates ("Page 3 is ready") are written to the window's
status bar, which NVDA can read on demand (NVDA+End) but won't announce
automatically in the background.

For the app to **speak announcements straight through NVDA** without
stealing focus from whatever you're reading:

1. Download the NVDA Controller Client from NV Access (part of the NVDA
   developer resources / add-on template).
2. Copy `nvdaControllerClient64.dll` into this app's folder and rename it
   to `nvdaControllerClient.dll`.
3. Restart the app - it will detect and use it automatically.

The app works fully without this step; it just means background page-ready
announcements go to the status bar instead of being spoken immediately.

## Saving a document for quick reopening later

Once at least one page has been OCR'd, whenever you close that document
(Ctrl+W, the File menu's Close Document, or by exiting the app entirely
with Alt+F4 or the window's close button) you're asked:

> Save "<document name>" so it can be reopened quickly later?

- **Yes** - opens a small dialog asking for a name to save it under
  (defaulting to the PDF's own file name, which you can change), then
  saves it and continues closing.
- **No** - continues closing without saving.
- **Cancel** - backs out and leaves the document open, exactly as if
  you hadn't tried to close it.

You're only ever asked this about a document you OCR'd fresh this
session. Reopening something you already saved (via View Saved
Documents, below) and then closing it again does NOT ask - it's
already saved and unchanged, so there's nothing new to confirm.

Saved documents are written as a standalone `.html` file inside a
`Saved Documents` sub-folder in your own AppData folder
(`%APPDATA%\AccessiblePDFReader\Saved Documents` - the same place
`config.json` already lives), not next to the app's own installed
location and not next to the source PDF. This keeps every saved
document in one consistent, always-writable place regardless of which
folder each PDF was originally opened from - and, importantly, works
correctly even when the app is installed into a protected folder like
`Program Files`, where a normal (non-administrator) run of the app
isn't allowed to create or write files at all.
Because it's a real, self-contained HTML file, you can also open it
directly in any web browser or HTML viewer outside this app entirely -
every OCR'd page is laid out under its own heading, readable top to
bottom. Reopening it from inside this app skips both re-uploading the
PDF and re-running OCR entirely - it loads the already-OCR'd pages
straight back out of that same file.

To reopen a saved document, use **View Saved Documents** - available
as a button next to Open Document on the upload screen, and from the
File menu (or the accessible popup menu opened with Alt). This lists
every document you've saved, from every source PDF, with its name,
page range, and when it was saved. Select one and press **Open** (or
just press Enter / double-click it), or **Delete** to remove a saved
document you no longer need.

## Choosing where documents are saved

By default, everything you save or export is written into
`%APPDATA%\AccessiblePDFReader\Saved Documents`. If you'd rather they
land somewhere else - a synced folder, a USB drive, wherever - open
**Choose Save Folder...** (File menu, the accessible Alt popup menu, or
the **Change Folder...** button inside the Save/Export dialog itself)
and pick a folder.

- The app checks straight away that it can actually write to the
  folder you picked (not just that it exists) and tells you clearly if
  it can't, so you find out immediately rather than the next time you
  try to save.
- Once set, **every** future save and export - HTML, PDF, or Plain
  Text - automatically goes into that folder, with no need to pick it
  again each time.
- If a previously-chosen folder ever becomes unavailable (e.g. a
  removable drive that's been unplugged), the app quietly falls back
  to the default AppData location for that save rather than failing it
  outright - open Choose Save Folder... again once the drive is back,
  or to pick a new one.

## Saving/exporting in HTML, PDF, or Plain Text

Press **Ctrl+S**, or choose **Save/Export Document...** (File menu,
popup menu), any time you have OCR'd content on screen - you don't
have to wait until closing the document. This opens the Save/Export
dialog, where you choose:

- **A name** for the file (defaults to the source PDF's name).
- **A format:**
  - **HTML** - the same format described above under "Saving a
    document for quick reopening later". This is the only format
    **View Saved Documents** can load back into the app.
  - **PDF** - a real, shareable PDF built directly from the OCR'd
    text, described in detail below.
  - **Plain Text (.txt)** - the bare OCR'd text with no formatting at
    all, openable by literally anything.
- Optionally, a different **save folder** for just this file, via the
  same **Change Folder...** button described above (this also updates
  your saved preference for next time).

PDF and Plain Text are one-way *exports*: because only the HTML format
stores everything needed to reload OCR'd content back into this app,
saving as PDF or Plain Text does **not** add an entry to **View Saved
Documents** - it simply writes the file to your chosen folder for you
to open or share elsewhere. If you want both - a quick-reopen copy in
this app AND a shareable PDF - just save the same document twice, once
in each format.

### Sharing an accessible PDF instead of the original

The whole point of this app is that the *original* PDF might be a
scanned image or handwritten notes with no real, readable text in it
at all - useless to a screen reader on its own. The **PDF** export
option solves that: it's built entirely from the OCR'd content
(exactly what's shown on screen and read by NVDA in this app), not a
picture of the original page. Concretely, compared to the original:

- The text is **real and selectable** - you can copy/paste it, search
  it, and any screen reader can read it directly, because it's actual
  text in the PDF, not pixels.
- **Headings** keep a clear visual hierarchy and are also added as
  real PDF **bookmarks** (every PDF reader's outline/table-of-contents
  panel), giving heading-level jump navigation similar to NVDA's "H"
  browse-mode command.
- **Tables** are drawn as real PDF tables (rows and columns), not
  flattened into run-on text.
- **Links** are real, clickable PDF link annotations.

One honest limitation: this is a big practical accessibility
improvement, but it is **not** a formally "tagged" PDF/UA document (the
ISO accessibility standard, which requires marking up the PDF's own
internal structure tree - a much heavier lift than is practical to add
here). If a recipient specifically needs a certified PDF/UA file, this
export won't satisfy that requirement on its own.

## Step-by-step keyboard-only walkthrough

Everything below can be done with Tab, Shift+Tab, Enter, Space, and
arrow keys - no mouse, and no Alt-letter shortcuts required.

1. Launch the app (`python main.py`, or the built `.exe`). Focus starts
   on the **Open Document** button.
2. Press **Enter** (or **Space**) on Open Document. This opens the
   standard Windows file picker.
3. Type or browse to your PDF, then press **Enter** to confirm. NVDA
   announces the page count once it's loaded.
4. Focus moves into the range panel automatically. From here you have
   several ways to start OCR - use whichever is most convenient:
   - **Press Tab** to reach the **From page** field, type a number,
     **Tab** to **To page**, type a number, then press **Enter** right
     there in either field - this submits the range immediately, no
     need to Tab all the way to the OK button.
   - Or keep tabbing past both fields to the **OK** button and press
     **Enter**/**Space** on it - same result.
   - Or, from anywhere on this screen, press **Ctrl+Enter** to submit
     the range without needing to Tab to anything.
   - To OCR the whole document instead, either Tab to the **OCR Entire
     Document** button and press **Enter**/**Space**, or press **F9**
     from anywhere on this screen.
   - Alt+O and Alt+E are also wired up for OK/OCR Entire Document, but
     depending on your exact Windows/NVDA setup they may or may not
     work reliably (this is a known limitation of how Windows treats
     Alt+letter combinations when a menu bar is present) - F9 and
     Ctrl+Enter above are the ones guaranteed to work every time.
5. The reading area announces "OCR IN PROGRESS, PLEASE WAIT" and then
   switches to the first page as soon as it's ready. Focus moves into
   the page content automatically.
6. Read with NVDA's normal browse-mode keys (arrow keys, H for
   headings, T for tables, K for links, etc. - see below for the full
   list of in-app navigation shortcuts).
7. When you're done, press **Ctrl+W** to close the document, or
   **Alt+F4** to exit the app entirely. If any pages were OCR'd, you'll
   be asked whether to save the document first (Yes/No/Cancel - just
   arrow to a choice and press Enter, or press the underlined letter).
8. To reopen something you saved earlier: from the Open Document
   screen, **Tab** to the **View Saved Documents** button and press
   **Enter**/**Space**. **Tab** into the list, use **arrow keys** to
   pick a document, then press **Enter** (or Tab to the **Open** button
   and press Enter/Space) to load it straight away - no re-OCR needed.

## Using the app

1. **Open Document** (button, or Ctrl+O) - NVDA announces the page count.
2. Either:
   - Enter a page range in **From**/**To** and press **OK** (or just
     press Enter in either field - it submits the range directly), or
   - Press **OCR Entire Document**.
3. Before any page is ready, the reading area shows "OCR IN PROGRESS,
   PLEASE WAIT" (announced automatically). As soon as the first page
   finishes, this is replaced by the actual page content.
4. While OCR keeps working on further pages in the background, whichever
   page is currently the last one ready shows a small "OCR IN PROGRESS —
   X% complete" note near the bottom - a sign there's more still coming.
   This updates live: if you stay on that page while OCR keeps going, the
   note automatically moves on to the next page and the percentage keeps
   climbing, with no need to navigate away and back to see the change.
   It disappears once OCR for the whole range is done.
5. Read the page normally with NVDA browse mode (arrow keys, H for
   headings, T for tables, K for links, etc.).
6. Navigate between OCR'd pages with:
   - **Ctrl+Page Down** - next page
   - **Ctrl+Page Up** - previous page
   - **Ctrl+Shift+Page Up** - first page of your selected range
   - **Ctrl+Shift+Page Down** - last page that's actually ready (if OCR
     is still working through the range, this is the current frontier,
     not necessarily the end of your selected range yet)
   - **F8** - "Go to Page" dialog: type the document's original page
     number and press OK to jump straight to it. Always type the actual
     PDF page number, even if you only OCR'd part of the document (e.g.
     pages 10-20 of a 100-page PDF) - if you want the page printed as
     "16", type 16, not its position (6) within that range.
   - **Ctrl+Shift+F** - "Find in Document" dialog: type a word or phrase
     and press OK. NVDA announces how many times it appears across
     every page OCR'd so far, then the view jumps to the page with the
     first match and selects/scrolls to it so NVDA reads that spot.
     Matching is case-insensitive and matches inside words too (like a
     normal browser find), not just whole words.
   - **Ctrl+W** - close the current document and return to the upload
     screen (Alt+F4 still closes the whole app)
   - **Ctrl+S** - open the Save/Export dialog (name, format - HTML/
     PDF/Plain Text - and save folder) for the document on screen, at
     any time (not only when closing it)

   (Ctrl+Home/Ctrl+End are deliberately not used: NVDA itself reserves
   them as its own "go to start/end of document" command whenever it's
   reading a document, so no in-app shortcut can use them.)

## Notes on cost and speed

Every page is one Gemini API call. Google's Gemini free tier has generous
but rate-limited quotas - very large documents processed with "OCR Entire
Document" may hit rate limits; if that happens the app will show the error
inline on that page's content rather than crashing, and you can retry that
range later. `gemini-2.5-flash` (the default model) is a good balance of
accuracy and speed/cost for this use case; you can change the model name
in `%APPDATA%\AccessiblePDFReader\config.json`.

## Project files

- `main.py` - entry point
- `gui.py` - the wxPython window, all UI logic, keyboard shortcuts, WebView display
- `pdf_processor.py` - PyMuPDF page rendering + real hyperlink extraction
- `gemini_ocr.py` - the Gemini API call and OCR prompt
- `config_manager.py` - local API key + save-folder/format preference storage (no server)
- `saved_documents.py` - saving/reopening/deleting OCR'd documents (HTML), plus PDF/TXT export
- `export_formats.py` - converts OCR'd page HTML into Plain Text and accessible PDF
- `nvda_speech.py` - optional direct NVDA speech via nvdaControllerClient.dll
