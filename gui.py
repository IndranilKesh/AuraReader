"""
gui.py
-------
The main wxPython window for AuraReader.

Design notes for accessibility:
  - Native wx widgets are used throughout (not custom-drawn controls),
    since native controls expose correct roles/states to UI Automation
    and NVDA out of the box.
  - Page content is displayed in wx.html2.WebView (Edge WebView2 on
    Windows). This is deliberate: a real browser control gives NVDA's
    browse mode native heading navigation (H), table navigation (T),
    link navigation (K), and character/word/line reading for free -
    we don't have to reimplement any of that.
  - Announcements are pushed straight to NVDA via nvda_speech (no
    focus stealing) when the optional controller DLL is present, and
    always mirrored to the status bar as a fallback.
"""

import ctypes
import functools
import html as html_lib
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser

import wx
import wx.html2 as webview

import config_manager
import integrity
import nvda_speech
import saved_documents
import pdf_processor
import audio_announcer
import beep_player
import bookmarks
import update_checker
from pdf_processor import PDFDocument, ImageDocument, IMAGE_EXTENSIONS
from gemini_ocr import ocr_batch_to_html, ask_about_document

APP_TITLE = "AuraReader"

# Kept in sync BY HAND with the same values recorded in two other
# places - AuraReader.iss's #define MyAppVersion / MyAppPublisher
# (what the installer itself reports) and version_info.txt's
# FileVersion/ProductVersion/CompanyName (what Windows Explorer's
# Properties dialog reports for main.exe). There's no single source of
# truth to read this from at runtime across all three - Inno Setup
# and PyInstaller's version-file are both static, compile-time-only
# mechanisms - so on_about's About AuraReader dialog (see below) uses
# these constants directly. Update all three together when the
# version actually changes.
APP_VERSION = "1.2.1"
APP_PUBLISHER = "Indranil Kesh"


def _bundled_resource_path(filename: str) -> str:
    """Resolves a filename (e.g. "help.html", "license.html") to its
    actual on-disk location - inside PyInstaller's own data directory
    when frozen (see main.spec, which bundles both files there via
    `datas`), or alongside this .py file when running from source.

    IMPORTANT: this is deliberately sys._MEIPASS, NOT
    os.path.dirname(sys.executable) - those are NOT the same
    directory for a modern PyInstaller onedir build. PyInstaller 6+
    places bundled `datas` files inside a "_internal" subfolder next
    to main.exe, not directly beside it - sys.executable's own
    directory is only where main.exe ITSELF lives. sys._MEIPASS is
    PyInstaller's own documented, version-stable way of pointing at
    wherever it actually put the bundled data files, regardless of
    whether that's "_internal", a different folder name in some other
    version, or (in --onefile builds) a temporary extraction folder -
    using it here instead of guessing a fixed layout is what makes
    this keep working across PyInstaller versions/settings. (A
    previous version of this function used sys.executable's directory
    instead, which is why F1/Help could work fine running from source
    but fail after building - the file genuinely wasn't at the path
    being checked.)

    Falls back to sys.executable's directory only in the essentially
    impossible case that a frozen build somehow doesn't have
    _MEIPASS set - not expected in practice, just defensive.

    Returns the path regardless of whether the file actually exists;
    callers (on_open_help / on_open_license) check that themselves."""
    if getattr(sys, "frozen", False):
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, filename)


_NVDA_CANCEL = None          # None = not looked up yet, False = not available


def _log_note(topic: str, text: str) -> None:
    """One diagnostic line in error.log (so a problem on the person's PC can be read afterwards)."""
    try:
        with open(os.path.join(config_manager.get_config_dir(), "error.log"), "a", encoding="utf-8") as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  {topic}: {text}\n")
    except Exception:
        pass


def _log_speech_note(text: str) -> None:
    _log_note("speech interruption", text)


def _bookmark_guard(fn):
    """A bookmark command must never fail silently: if anything goes wrong it
    is written to error.log with full details and the person is told."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception:
            _log_note("bookmarks", f"{fn.__name__} failed:\n{traceback.format_exc()}")
            try:
                self.announce("The bookmark command could not be completed. Details are in error.log.", interrupt=True)
            except Exception:
                pass
    return wrapper


def _nvda_cancel_speech():
    """Tells NVDA to stop whatever it is saying right now.

    NVDA's controller interface only QUEUES new text behind the speech that
    is already playing. So without this, a message that answers a shortcut
    (for example "Showing page 3 of 5") is heard only after NVDA has finished
    reading the current line - which sounds as if the shortcut did nothing.
    Uses nvdaController_cancelSpeech from nvdaControllerClient.dll (looked for
    in every place the DLL may be, under either of its usual names); only if
    that is not found does it try a cancel function of nvda_speech.py. What it
    found (or that nothing was found) is written once to error.log. If NVDA
    is not running it quietly does nothing."""
    global _NVDA_CANCEL
    if _NVDA_CANCEL is None:
        _NVDA_CANCEL = False
        found = "nothing found - speech cannot be interrupted"
        try:
            if sys.platform == "win32":
                dirs = []
                for d in (os.path.dirname(_bundled_resource_path("nvdaControllerClient.dll")),
                          getattr(sys, "_MEIPASS", None),
                          os.path.dirname(os.path.abspath(sys.executable)),
                          os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "_internal"),
                          os.path.dirname(os.path.abspath(__file__)),
                          os.getcwd()):
                    if d and d not in dirs:
                        dirs.append(d)
                for d in dirs:
                    for name in ("nvdaControllerClient.dll", "nvdaControllerClient64.dll"):
                        path = os.path.join(d, name)
                        if os.path.isfile(path):
                            try:
                                dll = ctypes.WinDLL(path)
                                _NVDA_CANCEL = dll.nvdaController_cancelSpeech
                                found = f"using {path}"
                            except Exception as ex:
                                found = f"could not use {path} ({type(ex).__name__}: {ex})"
                            break
                    if _NVDA_CANCEL:
                        break
                if not _NVDA_CANCEL and found.startswith("nothing"):
                    found += " (looked in: " + "; ".join(dirs) + ")"
            if not _NVDA_CANCEL:
                for attr in ("cancel_speech", "cancel"):
                    fn = getattr(nvda_speech, attr, None)
                    if callable(fn):
                        _NVDA_CANCEL = fn
                        found = f"using nvda_speech.{attr}"
                        break
        except Exception as ex:
            _NVDA_CANCEL = False
            found = f"lookup failed ({type(ex).__name__}: {ex})"
        _log_speech_note(found)
    if _NVDA_CANCEL:
        try:
            _NVDA_CANCEL()
        except Exception:
            pass


def _has_internet_connection(timeout: float = 1.2) -> bool:
    """Quick, best-effort check for whether this machine currently has
    a working internet connection - used to decide whether to prompt
    for Offline Mode at all (see MainFrame._maybe_prompt_offline_mode).
    Tries a couple of well-known, highly-available DNS servers over a
    raw TCP connection (no DNS lookup of our own needed, and nothing
    is sent/received beyond the connection handshake itself). Not
    perfect - a captive portal or a heavily filtered network could
    still fool it either way - but good enough to skip an unnecessary
    prompt when a connection clearly exists, and to offer Offline Mode
    when one clearly doesn't."""
    for host, port in (("8.8.8.8", 53), ("1.1.1.1", 53)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _page_body_fragment(full_page_html: str) -> str:
    """Just the readable content of one stored page (what build_page_html
    put between <body> and its key-handling <script>), dropping the
    old-format "Page N" label some previously saved pages still carry -
    the same extraction the export code does."""
    m = re.search(r"<body>(.*?)(?:<script|</body>)", full_page_html, re.DOTALL)
    inner = m.group(1) if m else full_page_html
    inner = re.sub(r"^\s*<p><strong>Page\s+\d+</strong></p>\s*", "", inner, count=1)
    return inner.strip()


# A long saved document used to be loaded into the reading pane in one piece
# (a 300-page book is several megabytes of page). The browser control accepts
# at most about 2 MB through SetPage, and a page that large also makes the
# whole program - and with it the keyboard handling NVDA depends on - crawl
# while it loads. So only a WINDOW of pages around the one being opened is
# loaded (up to _VIEW_WINDOW_BYTES of text); more pages are added at the end
# while the reader approaches it, so reading on never runs into a wall.
# Documents that fit in the window (most of them) are loaded whole, as before.
_VIEW_WINDOW_BYTES = 900_000
_VIEW_EXTEND_BYTES = 450_000
_VIEW_EXTEND_WHEN_PAGES_LEFT = 12
_VIEW_DIRECT_LOAD_BYTES = 1_200_000   # above this the page is loaded from a file, not through SetPage


def _choose_view_window(pages: list, sizes: dict, target: int, budget: int = _VIEW_WINDOW_BYTES) -> list:
    """Which pages (sorted) go into the reading document: all of them if they
    fit in `budget` bytes, otherwise a block around `target` - three pages
    ahead for every one behind, because people read forwards."""
    if not pages:
        return []
    if sum(sizes[n] for n in pages) <= budget:
        return list(pages)
    idx = next((i for i, n in enumerate(pages) if n >= target), len(pages) - 1)
    lo = hi = idx
    total = sizes[pages[idx]]
    while True:
        grew = False
        for _ in range(3):
            if hi + 1 < len(pages) and total + sizes[pages[hi + 1]] <= budget:
                hi += 1; total += sizes[pages[hi]]; grew = True
        if lo - 1 >= 0 and total + sizes[pages[lo - 1]] <= budget:
            lo -= 1; total += sizes[pages[lo]]; grew = True
        if not grew:
            break
    return pages[lo:hi + 1]


# Runs inside the continuous reading document (see
# MainFrame._build_continuous_html). __TARGET__ is the page the cursor
# should land on when the document first loads.
_CONTINUOUS_SCRIPT = """<script>
(function () {
    var reported = null, timer = null;
    function pageOf(node) {
        while (node) {
            if (node.nodeType === 1 && node.hasAttribute && node.hasAttribute('data-ar-page')) {
                return node.getAttribute('data-ar-page');
            }
            node = node.parentNode;
        }
        return null;
    }
    function report(n) {
        if (n === null || n === reported) { return; }
        reported = n;
        window.location.href = 'navcmd:pageat:' + n;
    }
    function check() {
        var sel = window.getSelection();
        var n = (sel && sel.anchorNode) ? pageOf(sel.anchorNode) : null;
        if (n === null && document.activeElement) { n = pageOf(document.activeElement); }
        report(n);
    }
    document.addEventListener('selectionchange', function () {
        clearTimeout(timer); timer = setTimeout(check, 300);
    });
    document.addEventListener('focusin', function () {
        clearTimeout(timer); timer = setTimeout(check, 150);
    });

    window.arGoto = function (n) {
        var el = document.getElementById('ar-page-' + n);
        if (!el) { return false; }
        reported = String(n);
        el.focus();
        // Also put the reading cursor at the very start of that page, so a
        // screen reader's cursor follows (focus alone can leave it behind).
        try {
            var sel = window.getSelection(), rng = document.createRange();
            rng.setStart(el, 0); rng.collapse(true);
            sel.removeAllRanges(); sel.addRange(rng);
        } catch (e) {}
        if (el.scrollIntoView) { el.scrollIntoView(); }
        return true;
    };
    window.arInsertPage = function (n, html) {
        if (document.getElementById('ar-page-' + n)) { return; }
        var sec = document.createElement('section');
        sec.id = 'ar-page-' + n;
        sec.setAttribute('data-ar-page', n);
        sec.setAttribute('aria-label', 'Page ' + n);
        sec.setAttribute('tabindex', '-1');
        sec.innerHTML = html;
        var all = document.querySelectorAll('section[data-ar-page]');
        for (var i = 0; i < all.length; i++) {
            if (parseInt(all[i].getAttribute('data-ar-page'), 10) > n) {
                all[i].parentNode.insertBefore(sec, all[i]);
                return;
            }
        }
        if (all.length) { all[all.length - 1].parentNode.insertBefore(sec, all[all.length - 1].nextSibling); }
        else { document.body.insertBefore(sec, document.body.firstChild); }
    };
    window.arSetIndicator = function (text) {
        var el = document.getElementById('ar-ocr-indicator');
        if (!el) { return; }
        el.innerHTML = '';
        var strong = document.createElement('strong');
        strong.textContent = text;
        el.appendChild(strong);
        el.hidden = !text;
    };

    // ---- Bookmarks (see bookmarks.py) ----
    // Where is the reading cursor? Returns {page, offset, context, n} as JSON
    // text (or "null"): the page, how many characters of text come before the
    // cursor on that page, and the few words there. n changes every time, so
    // two reports are never the same address.
    window.arCaretJson = function () {
        var info = null;
        try {
            var sel = window.getSelection();
            var node = sel && sel.rangeCount ? sel.anchorNode : null;
            var off = node ? sel.anchorOffset : 0;
            var holder = node;
            if (!holder && document.activeElement && document.activeElement.hasAttribute &&
                document.activeElement.hasAttribute('data-ar-off')) {
                holder = document.activeElement; node = holder; off = 0;
            }
            var sec = holder;
            while (sec && !(sec.nodeType === 1 && sec.hasAttribute && sec.hasAttribute('data-ar-page'))) {
                sec = sec.parentNode;
            }
            if (sec) {
                var rng = document.createRange();
                rng.setStart(sec, 0);
                rng.setEnd(node, off);
                var offset = rng.toString().length;
                var text = sec.textContent || '';
                var context = text.substr(offset, 120).replace(/\\s+/g, ' ').trim();
                if (!context) { context = text.substr(Math.max(0, offset - 80), 80).replace(/\\s+/g, ' ').trim(); }
                window.__arCaretSeq = (window.__arCaretSeq || 0) + 1;
                info = { page: parseInt(sec.getAttribute('data-ar-page'), 10), offset: offset,
                         context: context.substr(0, 80), n: window.__arCaretSeq };
            }
        } catch (e) { info = null; }
        return info ? JSON.stringify(info) : 'null';
    };
    // Fallback for when the app cannot read the answer directly.
    window.arReportCaret = function () {
        var json = window.arCaretJson();
        window.location.href = 'navcmd:bmcaret:' + (json === 'null' ? 'none' : encodeURIComponent(json));
    };

    // Puts the reading cursor at a saved position on page n. A tiny, named,
    // focusable marker is placed at the exact spot and given the focus: that
    // is what a screen reader reliably follows (the same thing a "skip to"
    // anchor does), and "Down arrow" then continues from that very line.
    // The marker holds no text, so it never changes any page text or offsets.
    function arClearMarker() {
        var old = document.getElementById('ar-bm-marker');
        if (old && old.parentNode) {
            var parent = old.parentNode;
            parent.removeChild(old);
            parent.normalize();
        }
    }
    function arPlaceAt(n, offset, label) {
        var el = document.getElementById('ar-page-' + n);
        if (!el) { return false; }
        reported = String(n);
        try {
            var current = document.getElementById('ar-bm-marker');
            if (current && current.getAttribute('data-ar-n') === String(n) &&
                current.getAttribute('data-ar-off') === String(offset) && document.activeElement === current) {
                return true;            // a repeat call and already there: do nothing, so nothing is read twice
            }
            arClearMarker();
            var walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
            var remaining = Math.max(0, offset), node = null, last = null, target = null, at = 0;
            while ((node = walker.nextNode())) {
                last = node;
                if (remaining <= node.nodeValue.length) { target = node; at = remaining; break; }
                remaining -= node.nodeValue.length;
            }
            if (!target && last) { target = last; at = last.nodeValue.length; }
            if (!target) { return window.arGoto(n); }
            var marker = document.createElement('span');
            marker.id = 'ar-bm-marker';
            marker.setAttribute('tabindex', '-1');
            marker.setAttribute('role', 'group');
            marker.setAttribute('aria-label', label || 'Bookmark');
            marker.setAttribute('data-ar-n', String(n));
            marker.setAttribute('data-ar-off', String(offset));
            marker.setAttribute('data-ar-off-marker', '1');
            marker.style.cssText = 'display:inline-block;width:0;height:0;overflow:hidden;outline:none;';
            var parent = target.parentNode;
            if (at <= 0) { parent.insertBefore(marker, target); }
            else if (at >= target.nodeValue.length) { parent.insertBefore(marker, target.nextSibling); }
            else { var rest = target.splitText(at); parent.insertBefore(marker, rest); }
            marker.focus({ preventScroll: true });
            var sel = window.getSelection(), rng = document.createRange();
            rng.setStartAfter(marker); rng.collapse(true);
            sel.removeAllRanges(); sel.addRange(rng);
            if (marker.scrollIntoView) { marker.scrollIntoView({ block: 'center' }); }
        } catch (e) { return window.arGoto(n); }
        return true;
    }
    // After the jump, the first focus the page receives (Windows handing focus
    // back once a dialog closes) runs arGoto and would pull the cursor to the
    // top of the page. For three seconds, if that is what happened, put the
    // cursor back on the bookmarked line. Anything else (the person moving
    // with the arrow keys) is left alone. Explicit page navigation clears it.
    window.__arPin = null;
    window.arGotoOffset = function (n, offset, label) {
        var ok = arPlaceAt(n, offset, label);
        window.__arPin = { n: n, offset: offset, label: label, until: Date.now() + 3000 };
        return ok;
    };
    setInterval(function () {
        var pin = window.__arPin;
        if (!pin) { return; }
        if (Date.now() > pin.until) { window.__arPin = null; return; }
        var sec = document.getElementById('ar-page-' + pin.n);
        var sel = window.getSelection();
        var displaced = sec && ((document.activeElement === sec && sel.anchorNode === sec) ||
                                document.activeElement === document.body || !sel.rangeCount);
        if (displaced) { arPlaceAt(pin.n, pin.offset, pin.label); }
    }, 200);

    window.arGoto(__TARGET__);
    window.addEventListener('focus', function once() {
        window.removeEventListener('focus', once);
        window.arGoto(__TARGET__);
    });
})();
</script>"""


def build_page_html(page_number: int, total_requested: int, fragment_html: str, links: list) -> str:
    """Wrap a single page's OCR fragment (plus any real hyperlinks) into a
    full HTML document.

    Deliberately does NOT print "Page N" as visible text anywhere in the
    returned HTML (earlier versions did, via a <p><strong>Page N</strong>
    </p> line right after <body>). That text was baked permanently into
    the exact string stored in self.pages_html[page_number] - which
    caused two real problems: it showed up as an unwanted extra line in
    every PDF/Word/plain-text export (see export_formats.py, which reads
    straight from that same stored string), AND it broke outright once
    Move Up/Move Down (see _move_current_page) could swap two pages'
    stored content between page numbers - the swapped content kept
    whatever "Page N" text it was ORIGINALLY stored with, so the page
    now sitting at position 1 would still visibly say "Page 2" (and vice
    versa) both on screen and in any export made afterward.

    The current page number is communicated a different way instead -
    see MainFrame.go_to_page/on_report_page_number: press F4 at any
    time to hear it spoken directly, read fresh from self.current_page
    every time, so it's automatically always correct even after
    reordering, and it's never part of the document content itself, so
    it can never leak into a save/export either. The window title is
    deliberately kept generic (just APP_TITLE, not page-specific) -
    NVDA's own Insert+T "report title bar" command would otherwise
    announce whatever page number happened to be in the title, and
    that's specifically NOT wanted: F4 is meant to be the one, single
    way to hear the current page."""
    links_html = ""
    if links:
        items = "\n".join(
            '<li><a href="{url}">{text}</a></li>'.format(
                url=html_lib.escape(l["url"], quote=True),
                text=html_lib.escape(l["text"]),
            )
            for l in links
        )
        links_html = f"<h2>Links on this page</h2>\n<ul>\n{items}\n</ul>"

    # ALL keyboard shortcuts are handled by this script running INSIDE the
    # page itself, not by EVT_CHAR_HOOK at the wx level. Earlier versions
    # split these across two mechanisms (EVT_CHAR_HOOK for the go-to-page
    # shortcut/Ctrl+Home/Ctrl+End, this script for Ctrl+Page Up/Down), on
    # the theory that EVT_CHAR_HOOK was reliable except for a specific
    # list of keys Chromium reserves for its own built-in behavior.
    # Real-world testing (after WebView2 was properly bundled and
    # genuinely active - not the older fallback engine it was silently
    # using before) showed that theory was wrong: EVT_CHAR_HOOK does not
    # fire reliably for ANY key while the WebView2 document view has
    # keyboard focus, which is where focus sits for nearly the whole time
    # you're reading, in both `python main.py` and the built .exe. So
    # everything now goes through this one proven mechanism instead.
    #
    # The script listens for the key, stops the browser's own default
    # behaviour for it, and asks the Python side to act by "visiting" a
    # fake navcmd: address, which gui.py intercepts before any real
    # navigation happens. This is contained entirely within the app and
    # cannot affect other applications or the rest of the system.
    #
    # First/last page use Ctrl+Shift+Page Up/Page Down, NOT Ctrl+Home/
    # Ctrl+End: NVDA itself reserves Ctrl+Home/Ctrl+End as its own
    # universal "go to start/end of document" command, intercepting them
    # before either the browser or this script ever sees them - no
    # in-page technique can override that.
    nav_script = """
<script>
(function () {
    // Tracks whether the CURRENT Alt press is still a "bare tap" - i.e.
    // no other key has been pressed while it's held down. Only a bare
    // tap (press AND release with nothing else in between) should open
    // the menu; if another key comes down while Alt is still held (e.g.
    // F4, for Alt+F4), this becomes false and that combination is left
    // completely alone, letting the browser/OS handle it normally - the
    // same way a native Windows menu bar distinguishes "tap Alt to open
    // the menu" from "hold Alt as a modifier for a shortcut".
    var altIsBareTap = false;
    // Called by the app after it swallowed the key that followed Alt (Alt+N /
    // Alt+P): the coming Alt release is then not a bare tap.
    window.arCancelAltTap = function () { altIsBareTap = false; };

    document.addEventListener('keydown', function (e) {
        var ctrl = e.ctrlKey, alt = e.altKey, shift = e.shiftKey;
        var key = (e.key || '').toLowerCase();

        if (e.key === 'Alt' && !ctrl && !shift) {
            // Alt just went down (or is auto-repeating while held - this
            // branch catches that too and simply leaves the flag as-is).
            // Don't act yet: wait for keyup to see if it was a bare tap.
            altIsBareTap = true;
            return;
        }
        if (altIsBareTap) {
            // Some other key came down while Alt was still held - this
            // is now a combination (e.g. Alt+F4), not a bare tap. Cancel
            // the pending "open menu" decision and let this combination
            // proceed completely untouched.
            altIsBareTap = false;
        }

        // Alt+N / Alt+P: next / previous bookmark (fallback for when the
        // system-level hook is not running).
        if (alt && !ctrl && !shift && (key === 'n' || key === 'p')) {
            e.preventDefault();
            e.stopPropagation();
            window.location.href = (key === 'n') ? 'navcmd:bmnext' : 'navcmd:bmprev';
            return;
        }

        // Grab Action Key (the key left of 1) - the layered command key.
        // The system-level hook (see _DocumentKeyHook) normally handles it
        // first; this is the fallback for when that hook is not running.
        // Press it, then within 4 seconds A, B or D (Esc cancels).
        if (window.__arGrabUntil && Date.now() < window.__arGrabUntil) {
            if (key === 'shift' || key === 'control' || key === 'alt' || key === 'capslock' || key === 'meta') { return; }
            if (!ctrl && !alt) {
                window.__arGrabUntil = 0;
                e.preventDefault();
                e.stopPropagation();
                var letter = (key === 'a' || key === 'b' || key === 'd') ? key : ((key === 'escape' || e.code === 'Backquote') ? 'esc' : 'other');
                window.location.href = 'navcmd:grabkey:' + letter;
                return;
            }
        }
        if (e.code === 'Backquote' && !ctrl && !alt && !shift) {
            e.preventDefault();
            e.stopPropagation();
            window.__arGrabUntil = Date.now() + 4000;
            window.location.href = 'navcmd:grabstart';
            return;
        }

        // Ctrl+Shift+Page Up/Down for first/last: NOT Ctrl+Home/Ctrl+End.
        // Those are reserved by NVDA itself as its universal "go to start/
        // end of document" command whenever it is reading a document -
        // NVDA claims them before the browser or this app ever sees them,
        // regardless of technique, so no in-app fix is possible for that
        // combination. This extends the already-working Ctrl+Page Up/Down
        // pattern instead, which NVDA does not reserve.
        if (ctrl && shift && e.key === 'PageUp') {
            e.preventDefault();
            window.location.href = 'navcmd:first';
            return;
        }
        if (ctrl && shift && e.key === 'PageDown') {
            e.preventDefault();
            window.location.href = 'navcmd:last';
            return;
        }
        if (ctrl && !shift && e.key === 'PageUp') {
            e.preventDefault();
            window.location.href = 'navcmd:prev';
            return;
        }
        if (ctrl && !shift && e.key === 'PageDown') {
            e.preventDefault();
            window.location.href = 'navcmd:next';
            return;
        }
        if (ctrl && shift && !alt && e.key === 'ArrowUp') {
            e.preventDefault();
            window.location.href = 'navcmd:moveup';
            return;
        }
        if (ctrl && shift && !alt && e.key === 'ArrowDown') {
            e.preventDefault();
            window.location.href = 'navcmd:movedown';
            return;
        }
        // F2/F3 - independent backup shortcuts for Move Up/Move Down,
        // in case Ctrl+Shift+Up/Down conflicts with NVDA's own browse-
        // mode key handling in some setups (NVDA can claim arrow-key
        // combinations for its own virtual-cursor navigation before
        // this app ever sees them, depending on version/settings).
        // Plain function keys are never claimed by NVDA browse mode,
        // matching the same reasoning F5/F6/F7/F8/F9 already rely on
        // elsewhere in this app.
        if (!ctrl && !shift && !alt && e.key === 'F2') {
            e.preventDefault();
            window.location.href = 'navcmd:moveup';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F3') {
            e.preventDefault();
            window.location.href = 'navcmd:movedown';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F4') {
            // Report Page Number - see gui.py's on_report_page_number
            // for why this exists (NVDA's own Insert+T isn't
            // something this app can rebind, and Insert+<key> combos
            // in general are claimed by NVDA before reaching any app).
            e.preventDefault();
            window.location.href = 'navcmd:pagenum';
            return;
        }
        if (ctrl && !shift && !alt && key === 'w') {
            e.preventDefault();
            window.location.href = 'navcmd:closedoc';
            return;
        }
        if (ctrl && !shift && !alt && key === 'o') {
            // Ctrl+O ("Open Document") - needed here for the exact same
            // reason as F6/F9 below: Chromium/WebView2 has its own
            // built-in handling for Ctrl+O (opening a native file picker
            // OF ITS OWN, unrelated to this app), which wins before the
            // wx menu accelerator table ever sees the keypress whenever
            // focus is inside this WebView2 document - which is where
            // focus sits for nearly the whole time you're reading (see
            // this whole script's opening comment in build_page_html).
            // Without this, Ctrl+O appeared to do nothing at all once a
            // document had been opened and its first page was on screen
            // - clicking "Open Document" with the mouse still worked
            // (that's a completely different code path, not a keyboard
            // shortcut), which is exactly the symptom that gave this
            // away.
            e.preventDefault();
            window.location.href = 'navcmd:open';
            return;
        }
        if (ctrl && !shift && !alt && key === 'v') {
            // Paste Document (see gui.py's on_paste_image) - pastes a
            // PDF or image copied from File Explorer (or an image
            // copied as a picture). Same reasoning as Ctrl+O just
            // above: this has to be intercepted here, not just left
            // to the browser's
            // own default paste behavior, since there's no editable
            // field on this read-only page for a native paste to do
            // anything with anyway.
            e.preventDefault();
            window.location.href = 'navcmd:paste';
            return;
        }
        if (ctrl && !shift && !alt && key === 's') {
            e.preventDefault();
            window.location.href = 'navcmd:save';
            return;
        }
        if (ctrl && !shift && !alt && key === 'q') {
            e.preventDefault();
            window.location.href = 'navcmd:ask';
            return;
        }
        if (ctrl && shift && !alt && key === 'f') {
            e.preventDefault();
            window.location.href = 'navcmd:find';
            return;
        }
        if (!ctrl && !shift && e.key === 'F8') {
            e.preventDefault();
            window.location.href = 'navcmd:goto';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F7') {
            e.preventDefault();
            window.location.href = 'navcmd:speakprogress';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F1') {
            e.preventDefault();
            window.location.href = 'navcmd:help';
            return;
        }
        // F6 ("Select Page Range...") and F9 ("Process Entire Document"):
        // needed here for the same reason as F7/F8/F1 above - these are
        // reached while range_panel is re-shown as a continuation
        // overlay on top of a document that's already being read (see
        // on_ok_range's docstring), and focus at that moment is very
        // often still inside this WebView2 document rather than on the
        // overlay's own controls. Without forwarding them here,
        // Chromium's own built-in handling of these two keys wins
        // first: F6 moves focus to the next pane INSIDE the WebView2
        // control itself (which is what NVDA was announcing as "WX web
        // view"), and F9 has no default action at all, so nothing
        // happened. The menu accelerator table entries for F6/F9 (see
        // gui.py's _build_menu) and on_char_hook's fallback remain in
        // place as before and still handle both keys normally whenever
        // focus is on a native wx control instead.
        if (!ctrl && !shift && !alt && e.key === 'F6') {
            e.preventDefault();
            window.location.href = 'navcmd:okrange';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F9') {
            e.preventDefault();
            window.location.href = 'navcmd:entiredoc';
            return;
        }
        if (!ctrl && !shift && !alt && e.key === 'F5') {
            // Same reasoning as F6/F9 immediately above - reached
            // whenever range_panel is showing (including the "just
            // appended new image page(s), come refine them" re-reveal -
            // see gui.py's _append_image_pages) while focus is still
            // inside this WebView2 document rather than on the panel's
            // own Refine Images button. Chromium's own default handling
            // of F5 is "reload the page", which would otherwise silently
            // eat this keypress and reload the current OCR'd page for
            // nothing.
            e.preventDefault();
            window.location.href = 'navcmd:refine';
            return;
        }
    }, true);

    document.addEventListener('keyup', function (e) {
        if (e.key === 'Alt' && altIsBareTap) {
            // Alt was pressed and released with nothing else in between -
            // a genuine bare tap. WebView2 claims Alt for itself before
            // the OS's native "activate the menu bar" handling ever sees
            // it, so instead of trying to make the real menu bar
            // activate, this opens an accessible popup menu with the
            // same items (see open_popup_menu in gui.py).
            altIsBareTap = false;
            e.preventDefault();
            window.location.href = 'navcmd:menu';
        }
    }, true);
})();
</script>
"""

    page_style = """
<style>
    /* Tells WebView2/Chromium this page is explicitly light-themed,
       so its "forced dark mode" auto-inversion (triggered when the
       OS/system is in dark mode) never applies to it at all. Without
       this, that auto-inversion heuristic can interact badly with the
       explicit !important color overrides below - inverting one
       property but not the other - and produce black text on a black
       background: completely invisible to a sighted person, while
       leaving the underlying text content (and so what NVDA reads)
       completely untouched, since screen readers work from the
       accessibility tree, not from rendered pixels. That mismatch -
       "NVDA reads it fine, but nothing is visible on screen" - is
       exactly the signature of this specific Chromium behavior.
       "only light" also stops the color-scheme-aware default UI
       (scrollbars, form controls) from flipping to a dark variant
       that could itself end up low-contrast against this page's
       explicit white background. */
    :root { color-scheme: light only; }

    /* Baseline, guaranteed-visible text - !important deliberately
       overrides any inline color/background styling the OCR'd HTML
       fragment itself might carry (gemini_ocr.OCR_RULES tells the
       model not to add any, but a model's own output is never 100%
       guaranteed to follow every instruction every time - one stray
       "style=\"color: white\"" or similar on a paragraph/heading
       would otherwise make that whole line invisible against the
       page's white background, with no way for a sighted reader to
       even tell it's there). Links get an explicit, standard "this is
       a link" blue instead of inheriting plain black, so they stay
       visually distinguishable from ordinary text. */
    body, p, h1, h2, h3, h4, h5, h6, li, td, th, span, div, strong, em {
        color: #000000 !important;
        background-color: transparent !important;
    }
    body { background-color: #ffffff !important; font-size: 1.05em; line-height: 1.5; }
    a { color: #0645AD !important; }
    a:visited { color: #551A8B !important; }

    /* A clearly visible, high-contrast selection highlight - the
       default selection color a browser picks can be theme-dependent
       and, on some systems/themes, low-contrast enough to be hard to
       actually see, which is exactly what makes it hard to tell how
       much of the document is currently selected. Explicit colors
       here guarantee the same clearly-visible highlight everywhere,
       regardless of system theme. */
    ::selection { background-color: #3399ff !important; color: #ffffff !important; }
    ::-moz-selection { background-color: #3399ff !important; color: #ffffff !important; }
</style>
<meta name="color-scheme" content="light only">
"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>AuraReader Document Page</title>{page_style}</head>
<body>
{fragment_html}
{links_html}
{nav_script}
</body>
</html>"""


class _DocumentKeyHook:
    """Safety net that makes the app's keyboard shortcuts (Ctrl+S, Ctrl+W,
    Ctrl+O, Ctrl+Q, Ctrl+V, Ctrl+Shift+F, Ctrl+Page Up/Down, Ctrl+Shift+Page
    Up/Down, Ctrl+Shift+Up/Down and F1-F9) work while a document is on screen.

    Why it exists: once a document is showing, keyboard input is delivered to
    the embedded Edge (WebView2) browser, which lives in a separate process.
    wx never sees those keys (so menu shortcuts and EVT_CHAR_HOOK are silent),
    and the in-page script only sees them when the browser itself has keyboard
    focus inside the page - which in real use it often does not have until a
    Tab is pressed by hand. Alt+F4 kept working only because Windows handles
    it itself.

    How it works: a Windows low-level keyboard hook sees every key press
    BEFORE it is delivered to any window, whichever process that window is in.
    The hook only acts while this app's main window is the active window, the
    document view is showing and the keyboard is not in a text box or combo
    box, so it can never touch typing in other programs or in this app's own
    entry fields; and while any dialog is open the dialog is the active
    window, so the hook stays out of the way. It does almost nothing inside
    the hook itself - it hands the work to the normal event loop with
    wx.CallAfter - because Windows disables a slow hook. If the hook cannot be
    installed, nothing changes: the in-page script and menus work as before."""

    WH_KEYBOARD_LL = 13
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    LLKHF_INJECTED = 0x10
    VK_SHIFT, VK_CONTROL, VK_MENU, VK_INSERT = 0x10, 0x11, 0x12, 0x2D
    REPEAT_GAP = 0.15        # seconds: ignores the same shortcut arriving twice in a blink

    def __init__(self, frame):
        self._frame = frame
        self._hook = None
        self._proc = None          # must stay referenced or the callback is freed
        self._user32 = None
        self._last = {}
        self._logged = 0

    # ------------------------------------------------------------ install
    def install(self):
        if sys.platform != "win32":
            return False
        try:
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            lresult = ctypes.c_ssize_t
            hookproc = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

            class KBDLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                            ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                            ("dwExtraInfo", ctypes.c_size_t)]

            user32.SetWindowsHookExW.argtypes = [ctypes.c_int, hookproc, wintypes.HINSTANCE, wintypes.DWORD]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallNextHookEx.restype = lresult
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            user32.GetAsyncKeyState.restype = ctypes.c_short
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            self._user32 = user32

            def callback(n_code, w_param, l_param):
                try:
                    if n_code == 0 and w_param in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN):
                        kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                        if not (kb.flags & self.LLKHF_INJECTED) and self._on_key(kb.vkCode, kb.scanCode):
                            return 1          # consumed: nobody else sees this key press
                except Exception:
                    pass
                return user32.CallNextHookEx(None, n_code, w_param, l_param)

            self._proc = hookproc(callback)
            self._hook = user32.SetWindowsHookExW(
                self.WH_KEYBOARD_LL, self._proc, kernel32.GetModuleHandleW(None), 0)
            self._log("installed" if self._hook else f"could not be installed (error {ctypes.get_last_error()})")
            return bool(self._hook)
        except Exception as exc:
            self._hook = None
            self._log(f"could not be installed ({exc})")
            return False

    def uninstall(self):
        if self._hook and self._user32 is not None:
            try:
                self._user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
        self._hook = None

    # ------------------------------------------------------------- logic
    def _log(self, text):
        try:
            with open(os.path.join(config_manager.get_config_dir(), "error.log"), "a", encoding="utf-8") as f:
                f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  system-level shortcut keys: {text}\n")
        except Exception:
            pass

    def _key_down(self, vk):
        return bool(self._user32.GetAsyncKeyState(vk) & 0x8000)

    def _should_act(self):
        """True only while this app's main window is the active window, the
        document view is showing, and the keyboard is not in a text field."""
        frame = self._frame
        if not frame.IsShown() or frame.IsIconized():
            return False
        if self._user32.GetForegroundWindow() != frame.GetHandle():
            return False        # another program, or one of our own dialogs/menus, is active
        web_view = getattr(frame, "web_view", None)
        if web_view is None or not web_view.IsShown():
            return False
        focused = wx.Window.FindFocus()
        if isinstance(focused, (wx.TextCtrl, wx.ComboBox)):
            return False
        return True

    # The Grab Action Key is the PHYSICAL key left of the 1 (scan code 0x29),
    # so it is the same key on every keyboard layout.
    GRAB_SCAN_CODE = 0x29
    # Keys that only modify other keys: they must not end a pending grab action.
    _MODIFIER_VKS = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x14, 0x5B, 0x5C}

    def _grab_action(self, vk, scan, ctrl, shift):
        """The layered command key. Returns None when this key press has
        nothing to do with it, otherwise True/False = swallow/pass on."""
        f = self._frame
        is_grab_key = (scan == self.GRAB_SCAN_CODE and not ctrl and not shift)
        if f._grab_layer_active():
            if vk in self._MODIFIER_VKS or ctrl:
                return None             # a modifier or a normal Ctrl shortcut: handled as usual, layer stays
            if not self._should_act():
                return None
            now = time.monotonic()
            if now - self._last.get(("grab", vk), 0.0) < self.REPEAT_GAP:
                return True
            self._last[("grab", vk)] = now
            if is_grab_key:
                key = "esc"             # the Grab Action Key again cancels
            else:
                key = {ord("A"): "a", ord("B"): "b", ord("D"): "d", 0x1B: "esc"}.get(vk, "other")
            f._grab_disarm()            # at once, before the GUI thread gets to it
            f._mark_user_command()
            wx.CallAfter(f.grab_command, key)
            return True
        if is_grab_key and self._should_act() and f.grab_layer_available():
            now = time.monotonic()
            if now - self._last.get(("grab", vk), 0.0) < self.REPEAT_GAP:
                return True
            self._last[("grab", vk)] = now
            f._grab_arm()               # at once, so a fast second key is not missed
            f._mark_user_command()
            wx.CallAfter(f._grab_cue)
            return True
        return None

    def _bookmark_step_action(self, vk, ctrl, shift, alt):
        """Alt+N / Alt+P: next / previous bookmark. Returns None if this key
        press is not one of those, otherwise True (swallowed)."""
        if not alt or ctrl or shift or vk not in (ord("N"), ord("P")):
            return None
        if self._key_down(self.VK_INSERT):
            return None
        f = self._frame
        if not self._should_act() or not f.grab_layer_available():
            return None
        now = time.monotonic()
        if now - self._last.get(("bm", vk), 0.0) < self.REPEAT_GAP:
            return True
        self._last[("bm", vk)] = now
        f._mark_user_command()
        # The key after Alt is swallowed here, so the page must not mistake
        # the coming Alt release for a bare Alt tap (which opens the menu).
        wx.CallAfter(f.bookmark_step, 1 if vk == ord("N") else -1, True)
        return True

    def _on_key(self, vk, scan=None):
        ctrl = self._key_down(self.VK_CONTROL)
        shift = self._key_down(self.VK_SHIFT)
        alt = self._key_down(self.VK_MENU)
        step = self._bookmark_step_action(vk, ctrl, shift, alt)
        if step is not None:
            return step
        if alt or self._key_down(self.VK_INSERT):
            return False        # Alt+... belongs to Windows; Insert is NVDA's own key
        grab = self._grab_action(vk, scan, ctrl, shift)
        if grab is not None:
            return grab
        action = self._action_for(vk, ctrl, shift)
        if action is None or not self._should_act():
            return False
        now = time.monotonic()
        if now - self._last.get((vk, ctrl, shift), 0.0) < self.REPEAT_GAP:
            return True         # same shortcut again within a blink: swallow, do not repeat it
        self._last[(vk, ctrl, shift)] = now
        self._frame._mark_user_command()
        wx.CallAfter(action)
        if self._logged < 3:
            self._logged += 1
            self._log(f"handled key code {vk} (ctrl={ctrl}, shift={shift}) - the browser did not get it first")
        return True

    def _action_for(self, vk, ctrl, shift):
        f = self._frame
        none = None
        if ctrl and not shift:
            return {
                ord("S"): lambda: f.on_export_document(none),
                ord("W"): f.close_current_document,
                ord("O"): lambda: f.on_upload(none),
                ord("Q"): lambda: f.on_ask_document(none),
                ord("V"): lambda: f.on_paste_image(none),
                0x22: lambda: f.go_to_relative(+1),     # Page Down
                0x21: lambda: f.go_to_relative(-1),     # Page Up
            }.get(vk)
        if ctrl and shift:
            return {
                ord("F"): f.open_find_dialog,
                0x22: lambda: f.on_nav_last(none),
                0x21: lambda: f.on_nav_first(none),
                0x26: lambda: f.on_move_page_up(none),  # Up
                0x28: lambda: f.on_move_page_down(none),
            }.get(vk)
        if not ctrl and not shift:
            return {
                0x70: lambda: f.on_open_help(none),         # F1
                0x71: lambda: f.on_move_page_up(none),      # F2
                0x72: lambda: f.on_move_page_down(none),    # F3
                0x73: lambda: f.on_report_page_number(none),  # F4
                0x74: lambda: f.on_refine_images(none),     # F5
                0x75: lambda: f.on_ok_range(none),          # F6
                0x76: lambda: f.on_speak_progress(none),    # F7
                0x77: f.open_go_to_page_dialog,             # F8
                0x78: lambda: f.on_ocr_entire(none),        # F9
            }.get(vk)
        return None


class ApiKeyDialog(wx.Dialog):
    """First-run (or 'change key') dialog asking for the Gemini API key.

    The key is masked (password-style, showing dots instead of
    characters) by default, with a Show/Hide toggle button next to it -
    the same convention as a password field on a login form, so the key
    isn't visible to anyone glancing at the screen while it's being
    entered or reviewed."""

    def __init__(self, parent, current_key=""):
        super().__init__(parent, title="Enter your Gemini API Key", size=(480, 220))
        self.panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        info = wx.StaticText(
            self.panel,
            label=(
                "This reader uses Google's Gemini API to OCR your documents.\n"
                "Get a free key from Google AI Studio, then paste it below."
            ),
        )
        vbox.Add(info, 0, wx.ALL, 10)

        label = wx.StaticText(self.panel, label="Gemini API key:")
        vbox.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self._key_visible = False

        self.key_row = wx.BoxSizer(wx.HORIZONTAL)
        self.key_ctrl = wx.TextCtrl(self.panel, value=current_key, style=wx.TE_PASSWORD)
        self.key_ctrl.SetName("Gemini API key")
        self.key_row.Add(self.key_ctrl, 1, wx.EXPAND | wx.RIGHT, 6)

        self.show_btn = wx.ToggleButton(self.panel, label="Show")
        self.show_btn.SetName("Show API key")
        self.show_btn.Bind(wx.EVT_TOGGLEBUTTON, self.on_toggle_show)
        self.key_row.Add(self.show_btn, 0)

        vbox.Add(self.key_row, 0, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(self.panel, wx.ID_OK, "Save")
        cancel_btn = wx.Button(self.panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        self.panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.key_ctrl.SetFocus()

    def on_toggle_show(self, event):
        """Swaps the key field for one with/without TE_PASSWORD styling.
        wx TextCtrls generally can't change that style flag once created,
        so the reliable, cross-version way to do this is to destroy the
        old control and create a new one in its place within the same
        sizer slot, carrying the current text and cursor position over."""
        current_value = self.key_ctrl.GetValue()
        insertion_point = self.key_ctrl.GetInsertionPoint()

        self._key_visible = self.show_btn.GetValue()
        new_style = 0 if self._key_visible else wx.TE_PASSWORD

        old_ctrl = self.key_ctrl
        new_ctrl = wx.TextCtrl(self.panel, value=current_value, style=new_style)
        new_ctrl.SetName("Gemini API key")

        self.key_row.Replace(old_ctrl, new_ctrl)
        old_ctrl.Destroy()
        self.key_ctrl = new_ctrl
        self.panel.Layout()

        self.key_ctrl.SetFocus()
        self.key_ctrl.SetInsertionPoint(insertion_point)
        self.show_btn.SetLabel("Hide" if self._key_visible else "Show")

    def get_key(self) -> str:
        return self.key_ctrl.GetValue().strip()


class TesseractPathDialog(wx.Dialog):
    """Lets the user point this app directly at their Tesseract OCR
    install (tesseract.exe), for when pdf_processor.configure_tesseract's
    own automatic detection (PATH, then the two common default install
    folders) doesn't find it - e.g. it was installed to a custom
    folder, or PATH hasn't been refreshed since installing (a common
    Windows gotcha: a Command Prompt or the app itself, if launched
    before Tesseract was installed, keeps its OLD copy of PATH until
    that specific window/process is closed and reopened - a brand new
    terminal or a full app restart is required, not just re-running
    the same session).

    A "Browse..." button opens a standard file picker defaulted to
    Tesseract's usual install folder, so the user doesn't have to type
    a path from memory; typing/pasting one directly also works."""

    _DEFAULT_BROWSE_DIR = r"C:\Program Files\Tesseract-OCR"

    def __init__(self, parent, current_path=""):
        super().__init__(parent, title="Set Tesseract OCR Path", size=(520, 220))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        info = wx.StaticText(panel, label=(
            "Only needed if AuraReader can't automatically find your Tesseract OCR "
            "install (used to read scanned pages while offline). Browse to, or type, "
            "the full path to tesseract.exe. Leave this blank to use automatic "
            "detection instead."
        ))
        info.Wrap(480)
        vbox.Add(info, 0, wx.ALL, 10)

        label = wx.StaticText(panel, label="Path to tesseract.exe:")
        vbox.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        path_row = wx.BoxSizer(wx.HORIZONTAL)
        self.path_ctrl = wx.TextCtrl(panel, value=current_path)
        self.path_ctrl.SetName("Path to tesseract.exe")
        path_row.Add(self.path_ctrl, 1, wx.EXPAND | wx.RIGHT, 6)

        browse_btn = wx.Button(panel, label="&Browse...")
        browse_btn.Bind(wx.EVT_BUTTON, self.on_browse)
        path_row.Add(browse_btn, 0)

        vbox.Add(path_row, 0, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "Save")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.path_ctrl.SetFocus()

    def on_browse(self, event):
        start_dir = self._DEFAULT_BROWSE_DIR if os.path.isdir(self._DEFAULT_BROWSE_DIR) else ""
        with wx.FileDialog(
            self, "Select tesseract.exe",
            defaultDir=start_dir, wildcard="tesseract.exe|tesseract.exe|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.path_ctrl.SetValue(dlg.GetPath())
                self.path_ctrl.SetInsertionPointEnd()

    def get_path(self) -> str:
        return self.path_ctrl.GetValue().strip()


class OcrLanguageDialog(wx.Dialog):
    """Sets which language(s) local Tesseract OCR should read scanned
    pages as (see pdf_processor.extract_page_html_local_ocr and
    config_manager.get_ocr_language/set_ocr_language).

    Getting this wrong is the single most common cause of garbled-
    looking Offline Mode OCR results - Tesseract does not auto-detect
    the script it's looking at, so a Bengali (or any non-English)
    document read with the language still set to English produces
    text that LOOKS like a bad scan but is actually just the wrong
    trained model being forced onto every glyph.

    Lists whatever language data is actually installed on this
    machine right now (pdf_processor.get_available_languages), so the
    user picks from what's really there rather than typing a code
    from memory and finding out later it isn't installed. A language
    that ISN'T installed yet has to be added separately - see this
    dialog's own on-screen note - Tesseract needs a distinct trained-
    data file per language, English being the only one bundled by
    default with most installers."""

    def __init__(self, parent):
        super().__init__(parent, title="Set Offline OCR Language", size=(480, 300))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        available = pdf_processor.get_available_languages()
        current = config_manager.get_ocr_language()

        if available:
            info_text = (
                "Which language should local OCR (Tesseract) expect scanned pages to be "
                "written in? Select one, or hold Ctrl and select more than one if a page "
                "mixes languages (e.g. English and Bengali)."
            )
        else:
            info_text = (
                "No language data was found for Tesseract, so this list is empty - only "
                "Tesseract's own detection is available, not this app's. Local OCR itself "
                "needs at least the English language data installed to work at all."
            )
        info = wx.StaticText(panel, label=info_text)
        info.Wrap(440)
        vbox.Add(info, 0, wx.ALL, 10)

        list_label = wx.StaticText(panel, label="Installed languages:")
        vbox.Add(list_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.lang_list = wx.ListBox(panel, choices=available, style=wx.LB_EXTENDED)
        self.lang_list.SetName("Installed OCR languages")
        for code in current.split("+"):
            idx = self.lang_list.FindString(code)
            if idx != wx.NOT_FOUND:
                self.lang_list.SetSelection(idx)
        vbox.Add(self.lang_list, 1, wx.EXPAND | wx.ALL, 10)

        note = wx.StaticText(panel, label=(
            "Need a language that isn't listed? Download its ...traineddata file from "
            "https://github.com/tesseract-ocr/tessdata and place it in Tesseract's own "
            "\"tessdata\" folder, then reopen this dialog."
        ))
        note.Wrap(440)
        vbox.Add(note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "Save")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.lang_list.SetFocus()

    def get_language(self) -> str:
        selected = [self.lang_list.GetString(i) for i in self.lang_list.GetSelections()]
        return "+".join(selected) if selected else "eng"


class AddBookmarkDialog(wx.Dialog):
    """Asks for a name for a new bookmark (Grab Action Key, then A)."""

    def __init__(self, parent, page: int, context: str = ""):
        super().__init__(parent, title="Add Bookmark", size=(420, 220))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)
        where = f"Page {page}" + (f': "{context[:50].rstrip()}"' if context else "")
        vbox.Add(wx.StaticText(panel, label=where), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
        vbox.Add(wx.StaticText(panel, label="Bookmark &name:"), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
        self.name_ctrl = wx.TextCtrl(panel, name="Bookmark name")
        self.name_ctrl.SetName("Bookmark name")
        self.name_ctrl.SetMaxLength(bookmarks.MAX_NAME_LENGTH)
        # Pre-filled (and selected) with the words at the cursor: a screen
        # reader reads them when the box opens, so the person hears which line
        # was captured. Typing replaces them; Enter keeps them as the name.
        suggestion = re.sub(r"\s+", " ", context or "").strip()[:40].rstrip()
        if suggestion:
            self.name_ctrl.SetValue(suggestion)
            self.name_ctrl.SelectAll()
        vbox.Add(self.name_ctrl, 0, wx.EXPAND | wx.ALL, 10)
        btn_sizer = wx.StdDialogButtonSizer()
        save_btn = wx.Button(panel, wx.ID_OK, "Save")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(save_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)
        panel.SetSizer(vbox)
        save_btn.SetDefault()
        self.name_ctrl.SetFocus()

    def get_name(self) -> str:
        """The typed name; empty means 'use the default' (see bookmarks.new_bookmark)."""
        return self.name_ctrl.GetValue().strip()


class BookmarkListDialog(wx.Dialog):
    """The document's bookmarks in reading order. In the normal mode Enter
    (or Go to) jumps to the chosen one; in delete mode the Delete button
    (after a yes/no question) removes the chosen one and the list stays open
    for more."""

    def __init__(self, parent, items: list, delete_mode: bool = False):
        title = "Delete Bookmark" if delete_mode else "Bookmarks"
        super().__init__(parent, title=title, size=(480, 340))
        self._delete_mode = delete_mode
        self._items = bookmarks.sorted_bookmarks(list(items))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)
        label = "Choose the bookmark to delete:" if delete_mode else "&Bookmarks:"
        vbox.Add(wx.StaticText(panel, label=label), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
        self.list_box = wx.ListBox(panel, name="Bookmarks")
        self.list_box.SetName("Bookmarks")
        vbox.Add(self.list_box, 1, wx.EXPAND | wx.ALL, 10)
        btn_sizer = wx.StdDialogButtonSizer()
        if delete_mode:
            self.action_btn = wx.Button(panel, wx.ID_ANY, "&Delete")
            self.action_btn.Bind(wx.EVT_BUTTON, self._on_delete)
            btn_sizer.AddButton(self.action_btn)
            close_btn = wx.Button(panel, wx.ID_CANCEL, "Close")
            btn_sizer.AddButton(close_btn)
        else:
            self.action_btn = wx.Button(panel, wx.ID_OK, "&Go to")
            btn_sizer.AddButton(self.action_btn)
            close_btn = wx.Button(panel, wx.ID_CANCEL, "Close")
            btn_sizer.AddButton(close_btn)
            self.list_box.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.EndModal(wx.ID_OK))
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)
        panel.SetSizer(vbox)
        self.action_btn.SetDefault()
        self._refresh(0)
        self.list_box.SetFocus()

    def _refresh(self, select: int):
        self.list_box.Set([bookmarks.describe(b) for b in self._items])
        if self._items:
            self.list_box.SetSelection(max(0, min(select, len(self._items) - 1)))
        self.action_btn.Enable(bool(self._items))

    def _on_delete(self, event):
        index = self.list_box.GetSelection()
        if index == wx.NOT_FOUND:
            return
        bm = self._items[index]
        answer = wx.MessageBox(f'Delete the bookmark "{bm["name"]}"?', "Delete Bookmark",
                               wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self)
        if answer != wx.YES:
            return
        del self._items[index]
        self._refresh(index)
        if not self._items:
            self.EndModal(wx.ID_CANCEL)

    def get_chosen(self):
        index = self.list_box.GetSelection()
        return self._items[index] if index != wx.NOT_FOUND else None

    def get_remaining(self) -> list:
        return list(self._items)


class GoToPageDialog(wx.Dialog):
    """Prompts for a page number and jumps straight to it.

    The number entered here is always the actual PDF page number - NOT
    a position counted from the start of whatever range has been OCR'd.
    That distinction matters whenever only part of a document has been
    processed (e.g. pages 10-20 of a 100-page PDF): the pages shown are
    still labelled and addressed by their real page numbers, so to jump
    to what's printed as "page 16" the user types 16 here, not 6 - the
    same as if the whole document had been OCR'd."""

    def __init__(self, parent):
        super().__init__(parent, title="Go to Page", size=(360, 180))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        label = wx.StaticText(
            panel,
            label="Enter the &document's original page number:",
        )
        vbox.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.page_ctrl = wx.TextCtrl(panel, name="Page number")
        self.page_ctrl.SetName("Page number")
        vbox.Add(self.page_ctrl, 0, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "OK")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.page_ctrl.SetFocus()

    def get_page_number(self):
        """Returns the entered page number as an int, or None if what was
        typed isn't a valid whole number."""
        text = self.page_ctrl.GetValue().strip()
        try:
            return int(text)
        except ValueError:
            return None


class FindDialog(wx.Dialog):
    """Prompts for a word or phrase to search for across every page that
    has finished OCR so far. The match is case-insensitive and matches
    anywhere inside a word (like a normal browser's own find), not only
    whole words."""

    def __init__(self, parent):
        super().__init__(parent, title="Find in Document", size=(360, 180))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        label = wx.StaticText(panel, label="Enter a &word or phrase to find:")
        vbox.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.term_ctrl = wx.TextCtrl(panel, name="Search term")
        self.term_ctrl.SetName("Search term")
        vbox.Add(self.term_ctrl, 0, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "OK")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.term_ctrl.SetFocus()

    def get_search_term(self) -> str:
        return self.term_ctrl.GetValue().strip()


class AskQuestionDialog(wx.Dialog):
    """Prompts for a free-form question about the current document -
    entry point for "Ask About Document..." (see gui.py's
    MainFrame.prompt_for_document_question). The question is answered
    by Gemini using the document's own OCR'd text as context (see
    gemini_ocr.ask_about_document) - an online-only feature, since
    there's no offline model this app could substitute here."""

    def __init__(self, parent):
        super().__init__(parent, title="Ask About Document", size=(420, 220))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        label = wx.StaticText(panel, label="Enter a &question about this document:")
        vbox.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.question_ctrl = wx.TextCtrl(panel, style=wx.TE_MULTILINE)
        self.question_ctrl.SetName("Question about this document")
        vbox.Add(self.question_ctrl, 1, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "&Ask")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.question_ctrl.SetFocus()

    def get_question(self) -> str:
        return self.question_ctrl.GetValue().strip()


WHATS_NEW_TITLE = f"What's New in {APP_TITLE} {APP_VERSION}"
WHATS_NEW_TEXT = """What's new in AuraReader version 1.2.1

Fixed in 1.2.1
- Reopening a long saved document, for example a book with bookmarks, no longer shows the "Error running JavaScript" message and no longer slows down NVDA and the keyboard. AuraReader now loads only the pages around the one you open, and adds the following pages automatically as you read towards the end, so you never reach a wall. Shorter documents load completely, as before.
- If the reading pane ever cannot run one of its helper scripts, you are no longer shown a message box. The details are written to error.log instead.
- Going to a page far from the pages already loaded, with Ctrl+Page Down, Go to Page or a bookmark, works as before.
- New Bookmark submenu: Menu, Document, Bookmark has Add Bookmark, Delete Bookmark and Bookmarks List. Each item shows its shortcut in its name, so you can learn it while arrowing through the menu.
- The User Guide now ends with a link to the AuraReader page on GitHub.

New in 1.2.0

Beep Mode
- While AuraReader processes the first page of a document, it plays a soft beep every couple of seconds, so you know it is working. The beeps stop as soon as the first page appears. NVDA stays silent during this time, so nothing talks over the beeps.
- The same soft beep now plays in the update window while a new version of AuraReader downloads.
- Beep Mode is the new default. In the Progress Report list next to the Open Document button you can choose Beep Mode, Voice Mode or Text Mode. The same choice is in Menu, Preference, Progress Report. If you chose Voice Mode or Text Mode before, AuraReader keeps your choice.
- Press F7 at any time to hear how much of the document has been processed.

Bookmarks and the Grab Action Key
- The Grab Action Key is the key to the left of the 1 (the grave accent or backtick key). Press it and you hear one short beep. Then press one letter within four seconds: A to add a bookmark, B to see the bookmarks and jump to one, D to delete one. Escape cancels.
- A, add a bookmark: the Add Bookmark box opens with the first words of your line already in the name box and selected, and your screen reader reads them, so you hear which line was captured. Press Enter to keep those words as the name, or type your own name, then choose Save.
- B, bookmarks: choose a bookmark and press Enter to go to it. The cursor lands on the bookmarked line, on its page, and your screen reader reads it.
- D, delete: choose a bookmark, choose Delete and confirm.
- Alt+N goes to the next bookmark and Alt+P to the previous one, from wherever your reading cursor is. They can be used again and again, and they announce which bookmark you reached, for example 2 of 5.
- Bookmarks are saved inside the file itself, in HTML saves and in PDFs exported in OCR format. Anyone you send the file to sees your bookmarks when they open it in AuraReader.
- If you close a document whose bookmarks are not saved yet, in any mode including Offline Mode, AuraReader asks whether to save them. Before, bookmarks made in an offline document were lost.
- When you open a document that has bookmarks, AuraReader tells you how many it has.

Speech
- Whatever you activate while NVDA is reading, such as changing page or using a bookmark command, is now announced at once and cuts off the current reading. Only background messages, such as OCR progress and OCR complete, still wait their turn.
- If a bookmark command ever fails, AuraReader now tells you and writes the details to error.log, instead of staying silent.

More reliable updates
- Updating from inside AuraReader is safer. Before the download starts, AuraReader asks about unsaved work, and then closes itself quickly and without further questions, so the installer is never left waiting for it.
- AuraReader now tries a second address if the first one is blocked on your network, and retries a download that was interrupted.
- The update installer writes a log file, setup.log, in the folder %TEMP%\\AuraReader-update, so a problem can be found.
- Every update is now checked before it is offered: it must be the exact file that was published, and it is verified again on your PC before it is installed.

Fixed in 1.0.3
- Content visibility: a document now shows on the screen straight away when you open it in a normal-size window. Before, the window looked empty until you maximised it. It also stays visible when you maximise or restore the window.

Fixed in 1.0.2
- Keyboard shortcuts, such as Ctrl+S to save and Alt+F4 to close, and the menus now respond normally after a document is opened. Before, they could stop working or react slowly.
- The Reading method box no longer lags when you move between its options with Up and Down Arrow.

What AuraReader does
- Reads scanned, printed and handwritten PDFs and images with OCR, and shows them as clean pages with headings, paragraphs, lists and tables that NVDA can read.
- A Reading method list next to the page range lets you choose OCR with Gemini (online), OCR with Tesseract (offline), or Open without OCR.
- Open without OCR: typed PDFs open straight away. AuraReader decides by itself if a page is typed or scanned.
- Much better offline reading for Bengali and other non-Latin scripts. For the best accuracy, use Menu, Preference, Download Accurate OCR Data.
- Down Arrow on the last line of a page moves to the next page, and Up Arrow on the first line moves to the previous page. Ctrl+Page Up and Ctrl+Page Down also turn pages.
- Save or export to HTML, PDF, Word or plain text. A document saved in OCR format reopens straight away, with no new OCR.
- When you save an image document as PDF, you can choose OCRed PDF (clean typed text) or Original PDF (straightened, cleaned pages that keep logos, signatures and stamps).
- Ask About Document lets you ask questions about the document you are reading.

Updates
- When a newer version is available, a message appears a few seconds after the program starts. Choose Yes and AuraReader downloads the update, installs it, and starts again by itself. You only need to allow the Windows permission prompt.
- You can also check at any time from Menu, Help, Check for Updates.

Where to read this again
- Menu, Help, What's New.
"""


class WhatsNewDialog(wx.Dialog):
    """Menu > Help > What's New. The text sits in one read-only multiline
    TextCtrl (same reasoning as AskAnswerDialog): NVDA can read it line by
    line, word by word, or select and copy it. The caret starts at the top
    so reading begins with the heading."""

    def __init__(self, parent):
        super().__init__(parent, title=WHATS_NEW_TITLE, size=(560, 480),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)
        text_ctrl = wx.TextCtrl(
            panel, value=WHATS_NEW_TEXT,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.BORDER_NONE,
        )
        text_ctrl.SetName("What's New")
        vbox.Add(text_ctrl, 1, wx.EXPAND | wx.ALL, 12)
        close_btn = wx.Button(panel, wx.ID_CANCEL, "Close")
        vbox.Add(close_btn, 0, wx.ALIGN_CENTER | wx.ALL, 6)
        panel.SetSizer(vbox)
        self.SetEscapeId(wx.ID_CANCEL)
        close_btn.SetDefault()
        text_ctrl.SetInsertionPoint(0)
        text_ctrl.SetFocus()


class AskAnswerDialog(wx.Dialog):
    """Displays the whole conversation so far for the current document
    (every question asked and its answer, in order - see
    MainFrame._ask_conversation), formatted like a chat log with "You"
    and "AuraReader" turns stacked one below the other.

    The WHOLE transcript - questions included, not just answers - sits
    in a single read-only multiline TextCtrl (not a StaticText label
    for the question, which was the earlier design): a StaticText is
    only ever announced once, all at once, when focus lands on it,
    with no way to review it word by word or character by character
    afterward. A TextCtrl gives NVDA's browse mode/say-all a real
    document to move through properly - arrow key by arrow key, word
    by word, or select/copy it - exactly like the answer already
    could, now extended to the question too."""

    def __init__(self, parent, conversation: list):
        super().__init__(parent, title="Ask About Document", size=(520, 440))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        transcript = "\n\n".join(
            f"You: {question}\n\nAuraReader: {answer}" for question, answer in conversation
        )
        transcript_ctrl = wx.TextCtrl(
            panel, value=transcript,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.BORDER_NONE,
        )
        transcript_ctrl.SetName("Conversation")
        vbox.Add(transcript_ctrl, 1, wx.EXPAND | wx.ALL, 12)

        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        ask_again_btn = wx.Button(panel, label="Ask &Another Question")
        close_btn = wx.Button(panel, wx.ID_CANCEL, "Close")
        btn_sizer.Add(ask_again_btn, 0, wx.ALL, 6)
        btn_sizer.Add(close_btn, 0, wx.ALL, 6)
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER)

        panel.SetSizer(vbox)
        self.SetEscapeId(wx.ID_CANCEL)
        close_btn.SetDefault()

        self.ask_again = False
        ask_again_btn.Bind(wx.EVT_BUTTON, self._on_ask_again)
        # Put the caret at the very end (the latest answer) rather than
        # the start of the whole transcript, so returning after "Ask
        # Another Question" lands right on the newest turn instead of
        # forcing a re-read of the entire conversation from the top
        # every time.
        transcript_ctrl.SetInsertionPointEnd()
        transcript_ctrl.SetFocus()

    def _on_ask_again(self, event):
        self.ask_again = True
        self.EndModal(wx.ID_CANCEL)


class OfflineModeDialog(wx.Dialog):
    """Shown ONLY when opening a document while this machine has been
    automatically detected as having no internet connection (see
    _has_internet_connection / MainFrame._maybe_prompt_offline_mode) -
    never when a connection is detected, and never again at all once
    the user has checked "Don't show this message again" (see
    config_manager.get_offline_dialog_skip/set_offline_dialog_skip).
    Asks whether to open THIS document in Offline Mode.

    Offline Mode reads the text already embedded in the PDF's own text
    layer (see PDFDocument.extract_page_html_offline), and - for
    scanned pages with no such text layer - falls back to a LOCAL OCR
    engine (Tesseract, via extract_page_html_local_ocr) that runs
    entirely on this machine. Either way, no internet connection or
    Gemini API key is needed at all. Its limitations are stated
    plainly in this dialog's own message so the user can make an
    informed choice each time:
      - scanned-page OCR only works if Tesseract OCR is separately
        installed on this computer (see pdf_processor.configure_tesseract)
      - Tesseract is not as reliable as Gemini's online OCR, especially
        for handwriting - printed/typed scans work best
      - heading/list/table structure is rebuilt with a best-effort
        heuristic rather than Gemini's own understanding of the page,
        so it may occasionally group things differently than the
        online mode would

    Answering "No" does NOT cancel opening the document - it simply
    continues with the normal online flow (Gemini OCR), in case the
    connection check was wrong (e.g. a captive portal) or the user
    wants to try anyway."""

    def __init__(self, parent):
        super().__init__(parent, title="Offline Mode", size=(480, 400))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        message_text = (
            "You're currently offline.\n\n"
            "Would you like to open this document in Offline Mode?\n\n"
            "Offline Mode reads text already built into the PDF, and can "
            "also OCR scanned pages using a local OCR engine on this "
            "computer - all without the internet or your Gemini API key. "
            "It has real limitations:\n\n"
            "\u2022 Scanned-page OCR only works if Tesseract OCR is "
            "installed on this computer, and is less accurate than the "
            "online OCR - especially for handwriting.\n"
            "\u2022 Headings, lists, and tables are rebuilt with a "
            "best-effort guess, and may not match the online mode's "
            "results exactly.\n"
            "\n"
            "Choosing \"No\" opens the document normally instead, using "
            "OCR over the internet as usual."
        )
        # A read-only multiline TextCtrl, not a plain StaticText label -
        # this gives NVDA's browse mode/say-all a real text document to
        # move through line by line, select, or copy, instead of a
        # single label that can only be announced all at once. Same
        # visible content either way, just genuinely reviewable rather
        # than only heard once when the dialog opens.
        message = wx.TextCtrl(
            panel, value=message_text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.BORDER_NONE,
        )
        message.SetName("Offline Mode limitations")
        message.SetBackgroundColour(panel.GetBackgroundColour())
        vbox.Add(message, 1, wx.EXPAND | wx.ALL, 12)

        self.skip_ctrl = wx.CheckBox(panel, label="&Don't show this message again")
        self.skip_ctrl.SetName("Don't show this message again")
        vbox.Add(self.skip_ctrl, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        yes_btn = wx.Button(panel, wx.ID_YES, "&Yes")
        no_btn = wx.Button(panel, wx.ID_NO, "&No")
        btn_sizer.Add(yes_btn, 0, wx.ALL, 6)
        btn_sizer.Add(no_btn, 0, wx.ALL, 6)
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER)

        panel.SetSizer(vbox)
        self.SetEscapeId(wx.ID_NO)

        yes_btn.Bind(wx.EVT_BUTTON, lambda evt: self.EndModal(wx.ID_YES))
        no_btn.Bind(wx.EVT_BUTTON, lambda evt: self.EndModal(wx.ID_NO))
        no_btn.SetDefault()
        no_btn.SetFocus()

    def get_skip_next_time(self) -> bool:
        return self.skip_ctrl.GetValue()


def choose_save_folder(parent) -> str:
    """Shared 'pick a folder to save/export OCR'd documents into' flow,
    used by MainFrame's File-menu (and Alt-key popup menu) 'Choose
    Save Folder...' item, the first-time save-folder prompt
    (maybe_prompt_for_save_folder), and the "your chosen folder is
    gone" prompt (ensure_save_folder_exists) below.

    Validates the chosen folder is actually writable BEFORE accepting
    it, rather than silently discovering that later at save time - a
    real, common case (e.g. a read-only folder, or a removable drive
    that's since been unplugged).

    Returns the new folder path on success, or None if the user
    cancelled or the chosen folder turned out not to be usable."""
    _ensure_foreground_for_dialog(parent)
    with wx.DirDialog(
        parent, "Choose a folder to save/export OCR'd documents into",
        defaultPath=saved_documents.get_saved_dir(),
    ) as dlg:
        if dlg.ShowModal() != wx.ID_OK:
            return None
        path = dlg.GetPath()

    if not saved_documents.is_folder_writable(path):
        _ensure_foreground_for_dialog(parent)
        wx.MessageBox(
            f"This app can't write to:\n\n{path}\n\nPlease choose a different folder.",
            "Folder not writable", wx.OK | wx.ICON_ERROR, parent,
        )
        return None

    config_manager.set_save_folder(path)
    return path


def _ensure_foreground_for_dialog(parent) -> None:
    """Some dialogs are shown immediately after another dialog just
    closed, with no fresh, direct user input event of their own in
    between - e.g. maybe_prompt_for_save_folder's "choose a save
    folder?" box, shown right after the user answers the "save this
    document?" Yes/No box. In that situation, Win32's foreground-
    activation restriction (see MainFrame._force_real_foreground's own
    docstring for the full explanation) can quietly stop the new
    dialog from genuinely becoming the OS foreground window even
    though wx and the dialog itself believe it succeeded - and NVDA
    relies on that real, OS-level foreground change to announce a new
    dialog automatically. Without it, NVDA stays completely silent on
    the new dialog until the user manually asks it to read the screen
    (Insert+B), which is exactly the symptom this works around: it
    forces the parent frame to genuine OS foreground immediately
    before such a dialog is shown, reusing the exact same
    AttachThreadInput technique MainFrame already relies on elsewhere
    for this identical class of problem."""
    force = getattr(parent, "_force_real_foreground", None)
    if callable(force):
        force()


def _log_unexpected_error(where: str) -> str:
    """Appends the current exception's full traceback to error.log in the
    app's config folder and returns that file's path. Used by
    _guarded below so a failure is never just a traceback in a terminal
    that a screen-reader user may not even be looking at."""
    import traceback
    try:
        path = os.path.join(config_manager.get_config_dir(), "error.log")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  {where} ---\n")
            f.write(traceback.format_exc())
        return path
    except Exception:
        return ""


def _guarded(where: str):
    """Decorator for the handlers behind Ctrl+S and Ctrl+W (and their menu
    items). If anything inside raises, the person hears and sees a plain
    message naming the error - and where the full details were saved -
    instead of the app silently dropping the dialog and dumping a
    traceback into the terminal."""
    def decorate(method):
        def wrapper(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except Exception as ex:
                log_path = _log_unexpected_error(where)
                try:
                    _ensure_foreground_for_dialog(self)
                    wx.MessageBox(
                        f"Something went wrong while {where}:\n\n{type(ex).__name__}: {ex}\n\n"
                        + (f"Full details were saved to:\n{log_path}" if log_path else ""),
                        "AuraReader - unexpected error", wx.OK | wx.ICON_ERROR,
                    )
                except Exception:
                    pass
        wrapper.__name__ = method.__name__
        wrapper.__doc__ = method.__doc__
        return wrapper
    return decorate


def maybe_prompt_for_save_folder(parent) -> None:
    """The first time the user reaches any part of the save/export
    system (Save/Export Document..., or the automatic "save before
    closing" prompt) and actually wants to save something, ask ONCE
    whether they'd like to choose their own folder for every OCR'd
    document (HTML, PDF, and Plain Text alike) to be saved/exported
    into, via a standard folder browse dialog - instead of silently
    defaulting to the app's own folder in AppData.

    Only ever asks once, no matter the answer (see
    config_manager.get_save_folder_prompt_shown/
    set_save_folder_prompt_shown) - after this, the user can still
    change their mind at any time via the File menu's "Choose Save
    Folder..." item (on_choose_save_folder below), which reuses the
    same choose_save_folder() helper this uses."""
    if config_manager.get_save_folder_prompt_shown():
        return
    config_manager.set_save_folder_prompt_shown(True)

    _ensure_foreground_for_dialog(parent)
    choice = wx.MessageBox(
        "Would you like to choose a folder for saving your OCR'd documents "
        "(HTML, PDF, and Plain Text)?\n\n"
        "If not, they'll be saved automatically to a default folder in "
        "your user profile.",
        "Choose a save folder?", wx.YES_NO | wx.ICON_QUESTION, parent,
    )
    if choice == wx.YES:
        choose_save_folder(parent)


def ensure_save_folder_exists(parent) -> None:
    """Checked every single time - unlike maybe_prompt_for_save_folder
    above, which only ever asks once - right before any save/export
    actually happens.

    If the user previously chose their own save folder and it's since
    been deleted, moved, or was on a removable drive that's been
    unplugged (see saved_documents.custom_save_folder_missing), this
    used to get silently recreated as an empty folder in the same
    place the next time anything was saved - not what someone who
    deliberately deleted it wants. Instead, this tells them it's gone
    and asks them to pick a new folder (the same standard browse
    dialog as choose_save_folder); whichever folder they pick becomes
    the new default from then on, exactly as if they'd chosen it any
    other time.

    If they cancel that picker, this leaves the missing folder as the
    stored preference untouched (so they'll be asked again next time,
    rather than the app quietly giving up on it) and the save/export
    that triggered this proceeds just this once using the app's own
    default folder instead - see saved_documents.get_saved_dir."""
    if not saved_documents.custom_save_folder_missing():
        return

    old_path = config_manager.get_save_folder()
    _ensure_foreground_for_dialog(parent)
    wx.MessageBox(
        f"Your chosen save folder no longer exists:\n\n{old_path}\n\n"
        "Please choose a folder to save your OCR'd documents into.",
        "Save folder not found", wx.OK | wx.ICON_WARNING, parent,
    )
    choose_save_folder(parent)


class SaveDocumentDialog(wx.Dialog):
    """Asks for a name and an export format for the current OCR'd
    document. Defaults the name to the source PDF's own file name, but
    the user is free to change it to anything they like. The folder it
    gets saved/exported into is no longer chosen here - see
    maybe_prompt_for_save_folder() and choose_save_folder() below;
    this dialog always just uses whatever folder is currently active
    (saved_documents.get_saved_dir()).

    Formats offered:
      - HTML - the only format 'View Saved Documents' can reopen later
        (it embeds the data needed to reload OCR'd content straight
        back into this app).
      - PDF - a real, selectable-text, shareable PDF built from the
        OCR'd content (see export_formats.to_accessible_pdf for
        exactly what this does and does not guarantee).
      - Word (.docx) - a real, editable Word document using Word's own
        Heading/List/Table styles (see export_formats.to_docx). Also
        what "export a PDF to Word" is under the hood - the same
        format either way, since a PDF-sourced and an image-sourced
        document produce the exact same OCR'd content shape.
      - Plain Text (.txt) - bare, unformatted, maximally compatible.

    PDF, Word, and Plain Text are one-way EXPORTS: unlike HTML, they
    are not added to the reopenable 'View Saved Documents' list (see
    saved_documents.export_document)."""

    FORMAT_CHOICES = [
        ("html", "HTML"),
        ("pdf", "PDF"),
        ("docx", "Word Document (.docx)"),
        ("txt", "Plain Text (.txt)"),
    ]

    def __init__(self, parent, default_name: str, default_format: str = None):
        super().__init__(parent, title="Save / Export Document", size=(480, 220))
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        name_label = wx.StaticText(panel, label="Enter a &name for this document:")
        vbox.Add(name_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.name_ctrl = wx.TextCtrl(panel, value=default_name)
        self.name_ctrl.SetName("Document name")
        vbox.Add(self.name_ctrl, 0, wx.EXPAND | wx.ALL, 10)

        format_label = wx.StaticText(panel, label="Save &as:")
        vbox.Add(format_label, 0, wx.LEFT | wx.RIGHT, 10)

        self.format_ctrl = wx.Choice(panel, choices=[label for _, label in self.FORMAT_CHOICES])
        self.format_ctrl.SetName("Save format")
        default_format = default_format or config_manager.get_default_export_format()
        default_index = next(
            (i for i, (code, _) in enumerate(self.FORMAT_CHOICES) if code == default_format), 0
        )
        self.format_ctrl.SetSelection(default_index)
        vbox.Add(self.format_ctrl, 0, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(panel, wx.ID_OK, "Save")
        cancel_btn = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(cancel_btn)
        btn_sizer.Realize()
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.ALL, 10)

        panel.SetSizer(vbox)
        ok_btn.SetDefault()
        self.name_ctrl.SetFocus()
        self.name_ctrl.SelectAll()

    def get_name(self) -> str:
        return self.name_ctrl.GetValue().strip()

    def get_format(self) -> str:
        idx = self.format_ctrl.GetSelection()
        if idx == wx.NOT_FOUND:
            idx = 0
        fmt = self.FORMAT_CHOICES[idx][0]
        config_manager.set_default_export_format(fmt)
        return fmt


class SavedDocumentsDialog(wx.Dialog):
    """Lists every previously saved HTML document AND every PDF/Plain
    Text export (across every source PDF a document was ever saved or
    exported from), so one can be reopened quickly, or removed. Shown
    from the Open Document screen's 'View Saved Documents' option.

    An HTML entry reopens straight back into this app's own reader
    (see MainFrame._load_saved_document_entry). A PDF or Plain Text
    entry carries no data this app could reload, so opening one of
    those instead launches it in Windows' own default application for
    that file type (see MainFrame._open_saved_document_entry) - the
    "Format" column tells them apart before you open one."""

    def __init__(self, parent):
        super().__init__(
            parent, title="Saved Documents", size=(680, 420),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        panel = wx.Panel(self)
        vbox = wx.BoxSizer(wx.VERTICAL)

        self.entries = saved_documents.list_saved_documents()

        self.list_ctrl = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list_ctrl.SetName("Saved documents")
        self.list_ctrl.InsertColumn(0, "Name", width=200)
        self.list_ctrl.InsertColumn(1, "Format", width=70)
        self.list_ctrl.InsertColumn(2, "Pages", width=70)
        self.list_ctrl.InsertColumn(3, "Saved", width=150)
        self.list_ctrl.InsertColumn(4, "Source file", width=160)
        self._populate_list()
        vbox.Add(self.list_ctrl, 1, wx.EXPAND | wx.ALL, 10)

        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.open_btn = wx.Button(panel, wx.ID_OK, "&Open")
        self.delete_btn = wx.Button(panel, label="&Delete")
        close_btn = wx.Button(panel, wx.ID_CANCEL, "Close")
        btn_sizer.Add(self.open_btn, 0, wx.ALL, 6)
        btn_sizer.Add(self.delete_btn, 0, wx.ALL, 6)
        btn_sizer.Add(close_btn, 0, wx.ALL, 6)
        vbox.Add(btn_sizer, 0, wx.ALIGN_CENTER)

        panel.SetSizer(vbox)
        self.SetEscapeId(wx.ID_CANCEL)

        self.open_btn.Bind(wx.EVT_BUTTON, self.on_open)
        self.delete_btn.Bind(wx.EVT_BUTTON, self.on_delete)
        self.list_ctrl.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.on_open)
        self.list_ctrl.Bind(wx.EVT_LIST_ITEM_SELECTED, lambda evt: self._update_button_states())
        self.list_ctrl.Bind(wx.EVT_LIST_ITEM_DESELECTED, lambda evt: self._update_button_states())

        if self.entries:
            self.list_ctrl.Select(0)
            self.list_ctrl.SetFocus()
        self._update_button_states()

    _FORMAT_LABELS = {"html": "HTML", "pdf": "PDF", "docx": "Word", "txt": "Text"}

    def _populate_list(self):
        self.list_ctrl.DeleteAllItems()
        for i, entry in enumerate(self.entries):
            frm = entry.get("range_from")
            to = entry.get("range_to")
            pages_str = f"{frm}-{to}" if frm is not None and to is not None else ""
            saved_at = entry.get("saved_at")
            saved_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(saved_at)) if saved_at else ""
            source_name = os.path.basename(entry.get("pdf_path") or "")
            format_str = self._FORMAT_LABELS.get(entry.get("format", "html"), "HTML")

            idx = self.list_ctrl.InsertItem(i, entry.get("display_name") or "Untitled document")
            self.list_ctrl.SetItem(idx, 1, format_str)
            self.list_ctrl.SetItem(idx, 2, pages_str)
            self.list_ctrl.SetItem(idx, 3, saved_str)
            self.list_ctrl.SetItem(idx, 4, source_name)

    def _update_button_states(self):
        has_selection = self.list_ctrl.GetFirstSelected() != -1
        self.open_btn.Enable(has_selection)
        self.delete_btn.Enable(has_selection)

    def get_selected_entry(self):
        idx = self.list_ctrl.GetFirstSelected()
        if idx == -1 or idx >= len(self.entries):
            return None
        return self.entries[idx]

    def on_open(self, event):
        if self.get_selected_entry() is None:
            return
        self.EndModal(wx.ID_OK)

    def on_delete(self, event):
        entry = self.get_selected_entry()
        if entry is None:
            return
        confirm = wx.MessageBox(
            f'Delete the saved document "{entry.get("display_name")}"? This cannot be undone.',
            "Delete saved document", wx.YES_NO | wx.ICON_WARNING, self,
        )
        if confirm != wx.YES:
            return
        saved_documents.delete_saved_document(entry.get("saved_path"))
        self.entries = saved_documents.list_saved_documents()
        self._populate_list()
        self._update_button_states()


class MainFrame(wx.Frame):
    # Order matters - see _create_display_mode_combo / _on_display_mode_changed,
    # which map a combo box index to its mode key by position (same order in
    # both lists). "Beep Mode" (new in 1.2) is first because it is the default.
    DISPLAY_MODE_CHOICES = ["Beep Mode", "Voice Mode", "Text Mode"]
    DISPLAY_MODE_KEYS = ["beep", "voice", "text"]

    # The "Reading method" combo box next to the page range (see
    # _create_ocr_method_combo). Index in OCR_METHOD_CHOICES matches the
    # same index in OCR_METHOD_KEYS - config_manager.OCR_METHODS.
    OCR_METHOD_KEYS = ["gemini", "tesseract", "native"]
    OCR_METHOD_CHOICES = ["OCR with Gemini", "OCR with Tesseract", "Open without OCR"]

    def __init__(self, initial_pdf_path=None):
        super().__init__(None, title=APP_TITLE, size=(1000, 750))

        # Locate a local Tesseract OCR install (if any) once up front,
        # so Offline Mode's scanned-page fallback (see _ocr_worker /
        # pdf_processor.extract_page_html_local_ocr) can use it without
        # re-detecting it on every single page. Safe to call even if
        # neither Tesseract nor pytesseract itself is installed - see
        # pdf_processor.configure_tesseract's own docstring.
        pdf_processor.configure_tesseract(config_manager.get_tesseract_path())

        self._initial_pdf_path = initial_pdf_path  # see _open_initial_pdf_path
        self.pdf = None
        self.pdf_path = None
        self.pages_html = {}          # page_number -> full html string
        self.current_page = None
        self.range_from = None
        self.range_to = None
        self._append_range_offset = 0        # see _append_pdf_pages / on_ok_range / on_ocr_entire
        self._combined_pages = None          # pages in the continuous reading document on screen (None = something else is showing)
        self.processing_lock = threading.Lock()
        self._webview_focus_pending = False  # see go_to_page / on_webview_loaded
        self._pending_find_term = None       # see open_find_dialog / on_webview_loaded
        self._pending_ocr_args = None        # see start_ocr / on_webview_loaded
        self._find_dialog_open = False       # see open_find_dialog
        self._ocr_running = False            # see start_ocr / _ocr_worker / go_to_page
        self._offline_mode = False           # True whenever NO Gemini call is needed (Tesseract or no-OCR) - see _apply_ocr_method
        self._ocr_method = config_manager.get_ocr_method()   # "gemini" | "tesseract" | "native" - see _apply_ocr_method
        self._first_page_held = False        # see _on_page_ready / _show_first_page (Open without OCR)
        self._native_ocr_fallback_pages = []   # pages Open-without-OCR had to read with local OCR (damaged built-in text)
        self._fast_hint_shown = set()          # languages already told about the quick OCR model this session
        self._ask_conversation = []          # see prompt_for_document_question / _on_answer_ready -
                                              # list of (question, answer) tuples for the CURRENT
                                              # document, reset whenever a document is opened or closed
        self._current_page_has_indicator = False  # see _refresh_current_page_indicator_if_needed
        self._combined_pages = None
        self._focus_attempts_left = 0        # see _focus_webview_robustly
        self._loaded_from_saved = False      # see _load_saved_document_entry / _maybe_save_before_closing
        self._bookmarks = []                 # this document's bookmarks (see bookmarks.py)
        self._bookmark_targets = {}          # saved files that hold them: {path: "html" | "pdf"}
        self._grab_until = 0.0               # Grab Action Key layer: active until this time
        self._bookmarks_unsaved = False      # bookmarks that are not yet inside any saved file
        self._last_jump = None               # (page, offset) of the bookmark we last jumped to
        self._closing_for_update = False     # True while the updater is about to close the program
        self._windowed = False               # the reading document holds only some of the pages (see _choose_view_window)
        self._view_file_url = None           # set when the reading document was opened from a temporary file
        self._caret_request = "add"          # why the page was asked for the cursor position: add | next | prev
        self._last_bookmark_step = 0.0

        # Fires every 3 seconds (started in start_ocr, stopped in
        # go_to_page/close_current_document/on_close) to speak "Please
        # wait" via NVDA - the Text Mode equivalent of the recorded
        # audio clip's repeating "please wait" (see
        # audio_announcer.play_once_then_repeat and
        # _on_please_wait_timer below). Only ever running in Text Mode;
        # in Voice Mode the recorded audio clips cover this instead and
        # NVDA speech is deliberately silent during the wait so the two
        # don't talk over each other - see start_ocr.
        self._please_wait_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_please_wait_timer, self._please_wait_timer)

        self._resize_repaint_call = None     # see _on_frame_resized
        self._last_handled_size = None       # see _on_frame_resized
        self._interrupt_until = 0.0          # see _mark_user_command
        self._ocr_method_settle_call = None  # see _on_ocr_method_changed
        self._build_menu()
        self._build_ui()
        # Maximise / restore / drag-resize: the embedded browser must be
        # told its new size and repainted, or it can stay blank.
        self.Bind(wx.EVT_SIZE, self._on_frame_resized)
        self.Bind(wx.EVT_MAXIMIZE, self._on_frame_resized)
        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        self._key_hook = _DocumentKeyHook(self)
        self._key_hook.install()
        self.CreateStatusBar()
        self.SetStatusText("Ready. Press Ctrl+O or the Open Document button to begin.")

        self.Bind(wx.EVT_CLOSE, self.on_close)

        # First-run API key check
        wx.CallAfter(self.ensure_api_key)

        # If launched with a PDF path (e.g. Windows opened it via "Open
        # with AuraReader" or because AuraReader is set as the default
        # PDF reader - see main.py), open it automatically instead of
        # waiting for the user to press Open Document themselves.
        # Deferred with CallAfter, same reasoning as ensure_api_key just
        # above: run after the window/event loop is genuinely up, not
        # from inside __init__ itself.
        if self._initial_pdf_path:
            wx.CallAfter(self._open_initial_pdf_path)

        # Automatic startup update check (see config_manager.
        # get_auto_check_updates / the "Automatically Check for Updates
        # on Startup" menu item). Deferred with wx.CallAfter, same
        # reasoning as above - runs once the window/event loop is
        # genuinely up rather than from inside __init__ itself - and
        # silent=True (the default), so this never interrupts startup
        # with a dialog unless a genuinely newer version exists.
        if config_manager.get_auto_check_updates():
            wx.CallAfter(update_checker.check_for_updates, self, APP_VERSION)

    # ---------------------------------------------------------------- UI

    def _make_bookmark_menu(self):
        """The Document > Bookmark submenu: the three bookmark commands, each
        with its shortcut in its name (so a screen reader reads it while
        arrowing through the menu). Used by both the menu bar and the pop-up
        menu. The shortcuts are the Grab Action Key layer, which the keyboard
        hook handles, so they are not registered as menu accelerators."""
        bookmark_menu = wx.Menu()
        add_item = bookmark_menu.Append(wx.ID_ANY, "&Add Bookmark (Grab Action Key, then A)")
        delete_item = bookmark_menu.Append(wx.ID_ANY, "&Delete Bookmark (Grab Action Key, then D)")
        list_item = bookmark_menu.Append(wx.ID_ANY, "&Bookmarks List (Grab Action Key, then B)")
        self.Bind(wx.EVT_MENU, lambda evt: self.grab_add_bookmark(), add_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.grab_delete_bookmark(), delete_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.grab_show_bookmarks(), list_item)
        return bookmark_menu

    def _build_menu(self):
        menubar = wx.MenuBar()

        # Everything still lives under ONE top-level menu bar entry
        # (see the single "&Menu" label further down) - only the
        # CONTENTS underneath it are now organized into five named
        # submenus (Document / Image / Navigation / Preference / Help)
        # instead of one long flat list with separators. Up/Down still
        # reaches everything the same way it always has; the submenus
        # just add a layer of Right-Arrow/Enter-to-drill-in grouping
        # on top, the same mechanism "Progress Report" and the old
        # "Other" submenu already used successfully before this
        # reorganization.
        #
        # CRITICAL: if you add or rename ANY item anywhere in this
        # menu bar (main or popup, at any nesting depth), double-check
        # it isn't claiming 'O' or 'E' as its own mnemonic - those two
        # letters specifically feed MSWWindowProc's low-level Alt+O/
        # Alt+E intercept elsewhere in this class, and even a single
        # OTHER item anywhere in the same attached menu bar claiming
        # one of them (even nested several submenus deep) has
        # previously been enough to break that intercept. "Document"
        # (D), "Image" (I), "Navigation" (N), "Preference" (P), and
        # "Help" (H) - the five submenu labels themselves - are all
        # safe.
        menu = wx.Menu()

        # ================================================= Document
        doc_menu = wx.Menu()
        open_item = doc_menu.Append(wx.ID_OPEN, "Open Doc&ument...\tCtrl+O")
        paste_image_item = doc_menu.Append(wx.ID_PASTE, "&Paste Document\tCtrl+V")
        saved_docs_item = doc_menu.Append(wx.ID_ANY, "&View Saved Documents...")
        export_item = doc_menu.Append(wx.ID_ANY, "&Save/Export Document...\tCtrl+S")
        close_doc_item = doc_menu.Append(wx.ID_ANY, "&Close Document\tCtrl+W")
        doc_menu.AppendSeparator()
        # Alt+O / Alt+E (real mnemonics) are handled at a much lower
        # level, in MSWWindowProc, not through anything menu-related.
        # F6 and F9 here are plain function-key accelerators, a
        # completely different, unrelated Windows mechanism, so giving
        # these two items "\tF6"/"\tF9" accelerator text is safe. This
        # is deliberately the PRIMARY mechanism for F6/F9, not just a
        # label - as long as this menu stays attached via
        # self.SetMenuBar (below), wx compiles this accelerator text
        # into a real, persistent AcceleratorTable entry that fires
        # regardless of which control currently has keyboard focus -
        # meaningfully more reliable than on_char_hook's EVT_CHAR_HOOK
        # fallback for these same two keys (still kept, further down,
        # purely as a redundant backup), since various native controls
        # in this app (WebView2 being the most notorious) can silently
        # swallow a key before EVT_CHAR_HOOK ever sees it.
        ok_range_item = doc_menu.Append(wx.ID_ANY, "Select Page Range...\tF6")
        entire_doc_item = doc_menu.Append(wx.ID_ANY, "Process Entire Document\tF9")
        doc_menu.AppendSeparator()
        doc_menu.AppendSubMenu(self._make_bookmark_menu(), "&Bookmark")
        menu.AppendSubMenu(doc_menu, "&Document")

        # ==================================================== Image
        # Refine Images (previously in Document) and Move Page Up/Down
        # (previously in Navigation) grouped together here instead -
        # all three are specifically about image-sourced pages/pasted
        # images, unlike the rest of Document/Navigation's contents.
        # Same F5/F2/F3 accelerators as before; only which submenu
        # each item lives under changed.
        image_menu = wx.Menu()
        refine_images_item = image_menu.Append(wx.ID_ANY, "Refine Images\tF5")
        move_up_item = image_menu.Append(wx.ID_ANY, "Move Page &Up\tF2")
        move_down_item = image_menu.Append(wx.ID_ANY, "Move Page &Down\tF3")
        menu.AppendSubMenu(image_menu, "&Image")

        # ================================================ Navigation
        # Standard Win32 menu accelerators do not reliably reach the
        # app while keyboard focus is inside the WebView2 document view
        # (it has its own separate, lower-level input handling that
        # doesn't cooperate with TranslateAccelerator), which is where
        # focus sits almost the entire time you're actually reading.
        # The real trigger for most of these is on_char_hook() below,
        # bound via EVT_CHAR_HOOK - these menu entries exist mainly so
        # the shortcuts are discoverable (e.g. via NVDA arrowing
        # through the menu), not as the sole trigger for them.
        nav_menu = wx.Menu()
        next_item = nav_menu.Append(wx.ID_ANY, "&Next Page\tCtrl+Page Down")
        prev_item = nav_menu.Append(wx.ID_ANY, "&Previous Page\tCtrl+Page Up")
        first_item = nav_menu.Append(wx.ID_ANY, "&First Page of Range\tCtrl+Shift+Page Up")
        last_item = nav_menu.Append(wx.ID_ANY, "&Last Page of Range\tCtrl+Shift+Page Down")
        goto_item = nav_menu.Append(wx.ID_ANY, "&Go to Page...\tF8")
        ask_item = nav_menu.Append(wx.ID_ANY, "&Ask About Document...\tCtrl+Q")
        speak_progress_item = nav_menu.Append(wx.ID_ANY, "&Speak Progress\tF7")
        find_item = nav_menu.Append(wx.ID_ANY, "&Find in Document...\tCtrl+Shift+F")
        page_num_item = nav_menu.Append(wx.ID_ANY, "&Report Page Number\tF4")
        menu.AppendSubMenu(nav_menu, "&Navigation")

        # ================================================ Preference
        pref_menu = wx.Menu()
        save_folder_item = pref_menu.Append(wx.ID_ANY, "Choose Save &Folder...")
        key_item = pref_menu.Append(wx.ID_ANY, "&Change Gemini API Key...")
        tesseract_item = pref_menu.Append(wx.ID_ANY, "Set &Tesseract OCR Path...")
        ocr_lang_item = pref_menu.Append(wx.ID_ANY, "Set Offline OCR &Language...")
        download_ocr_item = pref_menu.Append(wx.ID_ANY, "&Download Accurate OCR Data...")
        pref_menu.AppendSeparator()
        # The literal in-menu equivalent of the Progress Report combo
        # box next to the Open Document button (see
        # _create_display_mode_combo) - a wx.Menu can only hold
        # ordinary MenuItems, not a real combo box control, so radio
        # items are the standard, NVDA-friendly menu equivalent of a
        # two-way choice. Both controls always reflect and change the
        # exact same underlying setting - see _apply_display_mode.
        display_mode_menu = wx.Menu()
        beep_mode_item = display_mode_menu.AppendRadioItem(wx.ID_ANY, "&Beep Mode")
        voice_mode_item = display_mode_menu.AppendRadioItem(wx.ID_ANY, "&Voice Mode")
        text_mode_item = display_mode_menu.AppendRadioItem(wx.ID_ANY, "&Text Mode")
        current_display_mode = config_manager.get_display_mode()
        if current_display_mode == "beep":
            beep_mode_item.Check(True)
        elif current_display_mode == "voice":
            voice_mode_item.Check(True)
        else:
            text_mode_item.Check(True)
        pref_menu.AppendSubMenu(display_mode_menu, "&Progress Report")
        menu.AppendSubMenu(pref_menu, "&Preference")

        # ===================================================== Help
        help_menu = wx.Menu()
        check_updates_item = help_menu.Append(wx.ID_ANY, "Check for &Updates...")
        auto_update_item = help_menu.AppendCheckItem(
            wx.ID_ANY, "&Automatically Check for Updates on Startup"
        )
        auto_update_item.Check(config_manager.get_auto_check_updates())
        help_menu.AppendSeparator()
        # F1 keeps working exactly as before, since a wx accelerator
        # ("\tF1") is resolved against the whole attached menu bar
        # regardless of how deep inside a submenu the item itself
        # lives.
        user_guide_item = help_menu.Append(wx.ID_ANY, "&User Guide\tF1")
        whats_new_item = help_menu.Append(wx.ID_ANY, "&What's New")
        license_item = help_menu.Append(wx.ID_ANY, "&License Agreement")
        menu.AppendSubMenu(help_menu, "&Help")

        menu.AppendSeparator()
        exit_item = menu.Append(wx.ID_EXIT, "E&xit\tAlt+F4")

        menubar.Append(menu, "&Menu")
        self.SetMenuBar(menubar)

        self.Bind(wx.EVT_MENU, self.on_upload, open_item)
        self.Bind(wx.EVT_MENU, self.on_paste_image, paste_image_item)
        self.Bind(wx.EVT_MENU, self.on_view_saved_documents, saved_docs_item)
        self.Bind(wx.EVT_MENU, self.on_export_document, export_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.close_current_document(), close_doc_item)
        self.Bind(wx.EVT_MENU, self.on_ok_range, ok_range_item)
        self.Bind(wx.EVT_MENU, self.on_ocr_entire, entire_doc_item)
        self.Bind(wx.EVT_MENU, self.on_refine_images, refine_images_item)
        self.Bind(wx.EVT_MENU, self.on_ask_document, ask_item)
        self.Bind(wx.EVT_MENU, self.on_speak_progress, speak_progress_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("beep"), beep_mode_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("voice"), voice_mode_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("text"), text_mode_item)
        self.Bind(wx.EVT_MENU, self.on_choose_save_folder, save_folder_item)
        self.Bind(wx.EVT_MENU, self.on_change_key, key_item)
        self.Bind(wx.EVT_MENU, self.on_set_tesseract_path, tesseract_item)
        self.Bind(wx.EVT_MENU, self.on_set_ocr_language, ocr_lang_item)
        self.Bind(wx.EVT_MENU, self.on_download_accurate_ocr, download_ocr_item)
        self.Bind(wx.EVT_MENU, self.on_check_for_updates, check_updates_item)
        self.Bind(wx.EVT_MENU, self.on_toggle_auto_check_updates, auto_update_item)
        self.Bind(wx.EVT_MENU, self.on_nav_next, next_item)
        self.Bind(wx.EVT_MENU, self.on_move_page_up, move_up_item)
        self.Bind(wx.EVT_MENU, self.on_move_page_down, move_down_item)
        self.Bind(wx.EVT_MENU, self.on_report_page_number, page_num_item)
        self.Bind(wx.EVT_MENU, self.on_nav_prev, prev_item)
        self.Bind(wx.EVT_MENU, self.on_nav_first, first_item)
        self.Bind(wx.EVT_MENU, self.on_nav_last, last_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.open_go_to_page_dialog(), goto_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.open_find_dialog(), find_item)
        self.Bind(wx.EVT_MENU, self.on_open_help, user_guide_item)
        self.Bind(wx.EVT_MENU, self.on_whats_new, whats_new_item)
        self.Bind(wx.EVT_MENU, self.on_open_license, license_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.Close(), exit_item)

    def open_popup_menu(self):
        """Substitute for pressing Alt to activate the real menu bar.

        Once the WebView2 document view has keyboard focus (which is
        where focus sits for nearly the whole time you're reading), it
        claims the Alt key for itself before the OS's native "activate
        the menu bar" handling ever sees it - the exact same pattern as
        Ctrl+Page Up/Down and the other keys documented in on_char_hook.
        There's no way to make the REAL menu bar activate in that case.

        Instead, this builds a standard wx popup menu (the same kind you
        get from a right-click context menu) containing the same items as
        the real menu bar, bound to the exact same handler methods, and
        shows it with PopupMenu(). A wx popup menu is a completely
        ordinary, standard Windows menu as far as NVDA is concerned - it
        reads and navigates it exactly like any other menu - so this
        sidesteps the WebView2 problem entirely rather than fighting it.
        """
        menu = wx.Menu()

        # Mirrors the main menu bar's five-submenu structure exactly
        # (see _build_menu's own comment on why: Document / Image /
        # Navigation / Preference / Help) - same grouping, same items,
        # same mnemonics, just rebuilt as a standalone popup instead of
        # a menu bar entry. Kept in sync by hand with _build_menu
        # rather than sharing code, since a wx.Menu already attached to
        # a menu bar can't also be popped up standalone.

        # ================================================= Document
        doc_menu = wx.Menu()
        open_item = doc_menu.Append(wx.ID_ANY, "Open Doc&ument...\tCtrl+O")
        paste_image_popup_item = doc_menu.Append(wx.ID_ANY, "&Paste Document\tCtrl+V")
        saved_docs_item = doc_menu.Append(wx.ID_ANY, "&View Saved Documents...")
        export_item = doc_menu.Append(wx.ID_ANY, "&Save/Export Document...\tCtrl+S")
        close_item = doc_menu.Append(wx.ID_ANY, "&Close Document\tCtrl+W")
        doc_menu.AppendSeparator()
        ok_range_item = doc_menu.Append(wx.ID_ANY, "Select Page Range...\tF6")
        entire_doc_item = doc_menu.Append(wx.ID_ANY, "Process Entire Document\tF9")
        doc_menu.AppendSeparator()
        doc_menu.AppendSubMenu(self._make_bookmark_menu(), "&Bookmark")
        menu.AppendSubMenu(doc_menu, "&Document")

        # ==================================================== Image
        image_menu = wx.Menu()
        refine_images_item = image_menu.Append(wx.ID_ANY, "Refine Images\tF5")
        move_up_item = image_menu.Append(wx.ID_ANY, "Move Page &Up\tF2")
        move_down_item = image_menu.Append(wx.ID_ANY, "Move Page &Down\tF3")
        menu.AppendSubMenu(image_menu, "&Image")

        # ================================================ Navigation
        nav_menu = wx.Menu()
        next_item = nav_menu.Append(wx.ID_ANY, "&Next Page\tCtrl+Page Down")
        prev_item = nav_menu.Append(wx.ID_ANY, "&Previous Page\tCtrl+Page Up")
        first_item = nav_menu.Append(wx.ID_ANY, "&First Page of Range\tCtrl+Shift+Page Up")
        last_item = nav_menu.Append(wx.ID_ANY, "&Last Page of Range\tCtrl+Shift+Page Down")
        goto_item = nav_menu.Append(wx.ID_ANY, "&Go to Page...\tF8")
        ask_item = nav_menu.Append(wx.ID_ANY, "&Ask About Document...\tCtrl+Q")
        speak_progress_popup_item = nav_menu.Append(wx.ID_ANY, "&Speak Progress\tF7")
        find_item = nav_menu.Append(wx.ID_ANY, "&Find in Document...\tCtrl+Shift+F")
        page_num_item = nav_menu.Append(wx.ID_ANY, "&Report Page Number\tF4")
        menu.AppendSubMenu(nav_menu, "&Navigation")

        # ================================================ Preference
        pref_menu = wx.Menu()
        save_folder_item = pref_menu.Append(wx.ID_ANY, "Choose Save &Folder...")
        key_item = pref_menu.Append(wx.ID_ANY, "&Change Gemini API Key...")
        tesseract_item = pref_menu.Append(wx.ID_ANY, "Set &Tesseract OCR Path...")
        ocr_lang_item = pref_menu.Append(wx.ID_ANY, "Set Offline OCR &Language...")
        download_ocr_item = pref_menu.Append(wx.ID_ANY, "&Download Accurate OCR Data...")
        pref_menu.AppendSeparator()
        display_mode_popup_menu = wx.Menu()
        beep_mode_popup_item = display_mode_popup_menu.AppendRadioItem(wx.ID_ANY, "&Beep Mode")
        voice_mode_popup_item = display_mode_popup_menu.AppendRadioItem(wx.ID_ANY, "&Voice Mode")
        text_mode_popup_item = display_mode_popup_menu.AppendRadioItem(wx.ID_ANY, "&Text Mode")
        current_display_mode = config_manager.get_display_mode()
        if current_display_mode == "beep":
            beep_mode_popup_item.Check(True)
        elif current_display_mode == "voice":
            voice_mode_popup_item.Check(True)
        else:
            text_mode_popup_item.Check(True)
        pref_menu.AppendSubMenu(display_mode_popup_menu, "&Progress Report")
        menu.AppendSubMenu(pref_menu, "&Preference")

        # ===================================================== Help
        help_popup_menu = wx.Menu()
        check_updates_popup_item = help_popup_menu.Append(wx.ID_ANY, "Check for &Updates...")
        auto_update_popup_item = help_popup_menu.AppendCheckItem(
            wx.ID_ANY, "&Automatically Check for Updates on Startup"
        )
        auto_update_popup_item.Check(config_manager.get_auto_check_updates())
        help_popup_menu.AppendSeparator()
        user_guide_popup_item = help_popup_menu.Append(wx.ID_ANY, "&User Guide\tF1")
        whats_new_popup_item = help_popup_menu.Append(wx.ID_ANY, "&What's New")
        license_popup_item = help_popup_menu.Append(wx.ID_ANY, "&License Agreement")
        menu.AppendSubMenu(help_popup_menu, "&Help")

        menu.AppendSeparator()
        exit_item = menu.Append(wx.ID_ANY, "E&xit\tAlt+F4")

        self.Bind(wx.EVT_MENU, self.on_upload, open_item)
        self.Bind(wx.EVT_MENU, self.on_paste_image, paste_image_popup_item)
        self.Bind(wx.EVT_MENU, self.on_view_saved_documents, saved_docs_item)
        self.Bind(wx.EVT_MENU, self.on_export_document, export_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.close_current_document(), close_item)
        self.Bind(wx.EVT_MENU, self.on_open_help, user_guide_popup_item)
        self.Bind(wx.EVT_MENU, self.on_whats_new, whats_new_popup_item)
        self.Bind(wx.EVT_MENU, self.on_open_license, license_popup_item)
        self.Bind(wx.EVT_MENU, self.on_ok_range, ok_range_item)
        self.Bind(wx.EVT_MENU, self.on_ocr_entire, entire_doc_item)
        self.Bind(wx.EVT_MENU, self.on_refine_images, refine_images_item)
        self.Bind(wx.EVT_MENU, self.on_ask_document, ask_item)
        self.Bind(wx.EVT_MENU, self.on_speak_progress, speak_progress_popup_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("beep"), beep_mode_popup_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("voice"), voice_mode_popup_item)
        self.Bind(wx.EVT_MENU, lambda evt: self._on_display_mode_menu_selected("text"), text_mode_popup_item)
        self.Bind(wx.EVT_MENU, self.on_choose_save_folder, save_folder_item)
        self.Bind(wx.EVT_MENU, self.on_change_key, key_item)
        self.Bind(wx.EVT_MENU, self.on_set_tesseract_path, tesseract_item)
        self.Bind(wx.EVT_MENU, self.on_set_ocr_language, ocr_lang_item)
        self.Bind(wx.EVT_MENU, self.on_download_accurate_ocr, download_ocr_item)
        self.Bind(wx.EVT_MENU, self.on_check_for_updates, check_updates_popup_item)
        self.Bind(wx.EVT_MENU, self.on_toggle_auto_check_updates, auto_update_popup_item)
        self.Bind(wx.EVT_MENU, self.on_nav_next, next_item)
        self.Bind(wx.EVT_MENU, self.on_move_page_up, move_up_item)
        self.Bind(wx.EVT_MENU, self.on_move_page_down, move_down_item)
        self.Bind(wx.EVT_MENU, self.on_report_page_number, page_num_item)
        self.Bind(wx.EVT_MENU, self.on_nav_prev, prev_item)
        self.Bind(wx.EVT_MENU, self.on_nav_first, first_item)
        self.Bind(wx.EVT_MENU, self.on_nav_last, last_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.open_go_to_page_dialog(), goto_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.open_find_dialog(), find_item)
        self.Bind(wx.EVT_MENU, lambda evt: self.Close(), exit_item)

        self.PopupMenu(menu)
        menu.Destroy()

    def _create_ocr_method_combo(self, parent):
        """The "Reading method" combo box shown next to the page range.
        Lets the person decide, for THIS document, whether pages are read
        by Gemini OCR, by local Tesseract OCR, or directly from the
        PDF's own text with no OCR at all (typed documents - headings,
        paragraphs, lists and tables kept exactly as authored)."""
        self.ocr_method_combo = wx.ComboBox(
            parent, choices=self.OCR_METHOD_CHOICES, style=wx.CB_READONLY, name="Reading method",
        )
        self.ocr_method_combo.SetSelection(self.OCR_METHOD_KEYS.index(self._ocr_method))
        self.ocr_method_combo.Bind(wx.EVT_COMBOBOX, self._on_ocr_method_changed)
        return self.ocr_method_combo

    def _ocr_method_label_text(self) -> str:
        return self.OCR_METHOD_CHOICES[self.OCR_METHOD_KEYS.index(self._ocr_method)]

    def _mode_note(self) -> str:
        """Short suffix for announcements/progress text. Only Tesseract
        gets the historical "(Offline Mode)" wording; opening without OCR
        is not OCR at all, and Gemini needs no note."""
        return " (Offline Mode)" if self._ocr_method == "tesseract" else ""

    def _apply_ocr_method(self, method: str, persist: bool = True, sync_combo: bool = True):
        """Single place that changes the reading method. _offline_mode is
        kept as "no Gemini call needed", which is what the rest of the
        app (API-key check, save-on-close prompt...) already means by it.
        persist=True remembers an explicit OCR-engine choice for next
        time; the no-OCR choice is never remembered (see
        config_manager.get_ocr_method)."""
        if method not in self.OCR_METHOD_KEYS:
            method = "gemini"
        self._ocr_method = method
        self._offline_mode = method != "gemini"
        if persist:
            config_manager.set_ocr_method(method)
        if sync_combo and hasattr(self, "ocr_method_combo"):
            self.ocr_method_combo.SetSelection(self.OCR_METHOD_KEYS.index(method))

    def _on_ocr_method_changed(self, event):
        """Runs for EVERY Up/Down Arrow press in the Reading method box,
        so it must be instant: it only notes the choice in memory. Saving
        the choice and checking that Tesseract is installed (which starts
        tesseract.exe and can take a second) wait until the person has
        stopped moving, and run off the main thread, so the box never
        stalls between options."""
        method = self.OCR_METHOD_KEYS[self.ocr_method_combo.GetSelection()]
        self._apply_ocr_method(method, persist=False, sync_combo=False)
        try:
            if self._ocr_method_settle_call is not None:
                self._ocr_method_settle_call.Stop()
        except Exception:
            pass
        self._ocr_method_settle_call = wx.CallLater(700, self._on_ocr_method_settled, method)

    def _on_ocr_method_settled(self, method):
        self._ocr_method_settle_call = None
        if method != self._ocr_method:
            return

        def worker():
            try:
                config_manager.set_ocr_method(method)
            except Exception:
                pass
            if method == "tesseract":
                try:
                    missing = not pdf_processor.is_local_ocr_available()
                except Exception:
                    missing = True
                if missing:
                    # NVDA already reads the new selection itself; only
                    # speak when there is something extra to know.
                    wx.CallAfter(
                        self._announce_if_still_selected, "tesseract",
                        "Tesseract OCR was not found on this computer. Install it, or set its "
                        "location under Preference, Set Tesseract OCR Path, before pressing Submit.",
                    )

        threading.Thread(target=worker, daemon=True).start()

    def _announce_if_still_selected(self, method, message):
        try:
            if self._ocr_method == method:
                self.announce(message)
        except Exception:
            pass

    def _pick_initial_ocr_method(self) -> str:
        """Called when a PDF is opened. Looks at the file itself (see
        PDFDocument.detect_text_layer) and pre-selects: Open without OCR
        for a typed document; otherwise the OCR engine last chosen
        (Gemini, unless there is no internet connection, then Tesseract).
        Only a starting point - the person can change it in the Reading
        method box before pressing Submit. Returns "typed", "scanned"
        or "mixed" so the caller can say which it found."""
        try:
            kind = self.pdf.detect_text_layer()
        except Exception:
            kind = "scanned"
        if kind == "typed":
            method = "native"
        else:
            method = config_manager.get_ocr_method()
            if method == "gemini" and not _has_internet_connection():
                method = "tesseract"
        self._apply_ocr_method(method, persist=False)
        return kind

    def _create_display_mode_combo(self, parent):
        """Creates (but does not place - caller adds it to a sizer) the
        "Progress Report" combo box (Voice Mode / Text Mode - see
        config_manager.get_display_mode / _set_progress_display).

        Deliberately a plain control on the main panel (see _build_ui),
        NOT inside a wx.ToolBar - an earlier version of this lived on a
        toolbar via wx.ToolBar.AddControl(), which turned out to be
        unreliable (the control could fail to actually render). A
        combo box on an ordinary wx.Panel + wx.BoxSizer, the exact same
        pattern every other control in this app already uses
        successfully (the Open Document / View Saved Documents buttons
        right next to it, the page-range text fields, etc.), is far
        more dependable and just as reachable/discoverable for NVDA."""
        self.display_mode_combo = wx.ComboBox(
            parent,
            choices=self.DISPLAY_MODE_CHOICES,
            style=wx.CB_READONLY,
            name="Progress Report",
        )
        # Order matters here: DISPLAY_MODE_KEYS has the same order as
        # DISPLAY_MODE_CHOICES (Beep, Voice, Text) - _on_display_mode_changed
        # relies on that.
        current_mode = config_manager.get_display_mode()
        self.display_mode_combo.SetSelection(self.DISPLAY_MODE_KEYS.index(current_mode))
        self.display_mode_combo.Bind(wx.EVT_COMBOBOX, self._on_display_mode_changed)
        return self.display_mode_combo

    def _on_display_mode_changed(self, event):
        """Fired when the Progress Report combo box's selection changes."""
        index = self.display_mode_combo.GetSelection()
        if not 0 <= index < len(self.DISPLAY_MODE_KEYS):
            return
        self._apply_display_mode(self.DISPLAY_MODE_KEYS[index], sync_combo=False)

    def _apply_display_mode(self, mode: str, sync_combo: bool = True):
        """Persists the chosen Progress Report mode and, if OCR is genuinely in
        progress right now and the first page hasn't appeared yet (the
        only time this actually matters - see start_ocr), immediately
        switches the live feedback over to it instead of waiting for
        the next OCR run: stops whichever of the recorded audio clips /
        NVDA "Please wait" timer was active, and starts the other -
        same mutually-exclusive voice-XOR-text pairing start_ocr uses.
        Also re-renders the small status label/gauge and the main
        reading-pane waiting page (see _set_progress_display /
        _build_waiting_page_html).

        Shared by every way of changing this setting - the Display
        Mode combo box next to the Open Document button AND the File
        menu's (and popup menu's) "Progress Report" submenu radio items -
        so all of them behave identically and never disagree with each
        other. sync_combo=True (the default) also updates the combo
        box's own selection to match, for callers OTHER than the combo
        box itself (which is already showing the right selection by
        the time its own event fires)."""
        config_manager.set_display_mode(mode)
        if sync_combo:
            self.display_mode_combo.SetSelection(self.DISPLAY_MODE_KEYS.index(mode))
        if self._ocr_running and self.current_page is None:
            mode_note = self._mode_note()
            # Whatever was active is stopped first; then the chosen mode's
            # own feedback starts (same mutually-exclusive pairing as start_ocr).
            beep_player.stop()
            if mode == "beep":
                self._please_wait_timer.Stop()
                audio_announcer.stop()
                beep_player.start()
            elif mode == "voice":
                self._please_wait_timer.Stop()
                audio_announcer.play_once_then_repeat("ocr_in_progress", "please_wait")
                self.announce(f"{self._ocr_progress_percent()} percent.")
            else:
                audio_announcer.stop()
                self.announce(f"OCR in Progress{mode_note}, {self._ocr_progress_percent()} percent.")
                self._please_wait_timer.Start(3000)
            self._set_progress_display(
                f"OCR in Progress{mode_note}, {self._ocr_progress_percent()}%",
                self._ocr_progress_percent(),
            )
            self._show_raw_html(self._build_waiting_page_html(mode_note), "")

    def _on_display_mode_menu_selected(self, mode: str):
        """Fired when "Beep Mode", "Voice Mode" or "Text Mode" is chosen from the
        File menu's (or popup menu's) "Progress Report" submenu - the
        literal in-menu-bar way to change this setting, for anyone who
        wants it reachable through Alt/menu navigation rather than
        Tab-ing to the combo box next to the Open Document button.
        Both controls always show and control the exact same setting -
        see _apply_display_mode."""
        self._apply_display_mode(mode, sync_combo=True)

    def _set_progress_display(self, text: str, percent: int):
        """Shows OCR progress in whichever form the "Progress Report" combo
        box currently selects (see config_manager.get_display_mode):

        - "voice": no spoken/visual "OCR in Progress" or "Please wait"
          phrasing at all (see start_ocr / _on_please_wait_timer for
          why NVDA stays silent on those specifically) - just the
          bare percentage number (e.g. "45%") in the label, on its own.
        - "text": the on-screen text label ("OCR in Progress, N%" or
          similar - see start_ocr / _on_page_ready) is shown as before.

        Only ever relevant BEFORE the first page of the current range is
        displayed. Once it appears (see _on_page_ready), any further
        background-OCR status for the rest of the range goes back to
        plain text regardless of this setting."""
        clamped = max(0, min(100, int(percent)))
        if config_manager.get_display_mode() in ("voice", "beep"):
            self.progress_label.SetLabel(f"{clamped}%")
        else:
            self.progress_label.SetLabel(text)
        self.progress_label.Show()
        self.Layout()

    def _hide_progress_display(self):
        """Clears/hides the progress text label (see
        _set_progress_display) - called wherever the OCR-in-progress
        indicator should disappear entirely: once the first page is
        actually shown (go_to_page), and on every reset point that
        previously just cleared progress_label's text (new upload,
        closing a document, loading a saved document)."""
        self.progress_label.SetLabel("")
        self.progress_label.Show()
        self.Layout()

    def _on_please_wait_timer(self, event):
        """Fires every 3 seconds while self._please_wait_timer is
        running (started in start_ocr, only in Text Mode). Speaks
        "Please wait" via NVDA for as long as we're still genuinely
        waiting on the first page; stops itself the moment that's no
        longer true (belt-and-suspenders alongside the explicit
        .Stop() calls in go_to_page / close_current_document /
        on_close, in case this fires in the narrow window right before
        one of those runs)."""
        if self._ocr_running and self.current_page is None:
            self.announce("Please wait.", background=True)
        else:
            self._please_wait_timer.Stop()

    def _build_waiting_page_html(self, mode_note: str) -> str:
        """Builds the HTML shown in the main reading pane (self.web_view)
        while waiting for the first page of a document to finish OCR
        (see start_ocr / _on_display_mode_changed) - this is the
        prominent, main-content-area version of the OCR-in-progress
        message (as opposed to the small status label above the
        reading pane - see _set_progress_display), and is what a
        low-vision user actually sees filling most of the window, and
        what NVDA browse mode lands on and reads.

        Mode-aware, same as _set_progress_display:
        - "text": the words "OCR in Progress" (plus the percentage) are
          shown, exactly as before this feature existed.
        - "voice": neither "OCR in Progress" nor "Please wait" is shown
          anywhere - just the bare percentage number (e.g. "45%"), same
          as the small label above the reading pane (see
          _set_progress_display). This page is only set once per OCR
          run (see start_ocr) rather than live-updated tick by tick, so
          the percentage shown here reflects whatever
          _ocr_progress_percent() was at that moment (typically 0%
          right at the start) - the small label is what actually
          updates live as pages complete."""
        percent = max(0, min(100, int(self._ocr_progress_percent())))
        if config_manager.get_display_mode() in ("voice", "beep"):
            return (
                "<html><body>"
                '<div style="display:flex;align-items:center;justify-content:center;'
                'height:80vh;">'
                f'<p style="font-size:2em;">{percent}%</p>'
                "</div>"
                "</body></html>"
            )
        return (
            "<html><body>"
            f"<p><strong>OCR in Progress{mode_note}</strong></p>"
            f"<p>{self._ocr_progress_percent()}% complete</p>"
            "</body></html>"
        )

    def _restrict_to_digits(self, ctrl: wx.TextCtrl) -> None:
        """Restricts `ctrl` to digit characters only (0-9) - used for
        the From/To page-range fields, which should never contain
        letters. Implemented with plain EVT_CHAR/EVT_TEXT handlers
        rather than a wx validator class, since wx.TextValidator isn't
        available in every wxPython build (see the comment where this
        is called, in _build_ui)."""

        def _on_char(event):
            keycode = event.GetKeyCode()
            # Ctrl/Cmd combos (copy, paste, select-all, etc.) and the
            # usual non-printing navigation/editing keys always pass
            # through untouched - only an actual non-digit CHARACTER
            # being typed gets blocked below.
            if event.ControlDown() or event.CmdDown() or event.AltDown():
                event.Skip()
                return
            if keycode in (
                wx.WXK_BACK, wx.WXK_DELETE, wx.WXK_LEFT, wx.WXK_RIGHT,
                wx.WXK_UP, wx.WXK_DOWN, wx.WXK_HOME, wx.WXK_END,
                wx.WXK_TAB, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, wx.WXK_ESCAPE,
            ):
                event.Skip()
                return
            if 48 <= keycode <= 57:  # '0'-'9'
                event.Skip()
                return
            if keycode < 32 or keycode >= 256:
                # Non-printing/special key with no character of its own
                # (e.g. a function key) - nothing to filter, let it
                # through rather than risk swallowing something needed.
                event.Skip()
                return
            # Anything else (letters, symbols, punctuation) - simply
            # don't call event.Skip(), which vetoes the keystroke.

        def _on_text(event):
            # Safety net for anything that slips past _on_char anyway -
            # most notably pasted text (Ctrl+V), which arrives as a
            # whole string rather than individual key events. Strips
            # non-digits back out immediately, preserving the cursor
            # position as closely as possible.
            value = ctrl.GetValue()
            digits_only = "".join(ch for ch in value if ch.isdigit())
            if digits_only != value:
                insertion_point = ctrl.GetInsertionPoint()
                removed_before_cursor = len(value[:insertion_point]) - len(
                    "".join(ch for ch in value[:insertion_point] if ch.isdigit())
                )
                # ChangeValue (not SetValue) deliberately does NOT fire
                # another EVT_TEXT, avoiding infinite recursion here.
                ctrl.ChangeValue(digits_only)
                ctrl.SetInsertionPoint(max(0, insertion_point - removed_before_cursor))
            event.Skip()

        ctrl.Bind(wx.EVT_CHAR, _on_char)
        ctrl.Bind(wx.EVT_TEXT, _on_text)

    def _build_ui(self):
        panel = wx.Panel(self)
        main_sizer = wx.BoxSizer(wx.VERTICAL)

        # --- Upload row ---
        upload_row = wx.BoxSizer(wx.HORIZONTAL)

        # "(Ctrl+O)" is plain text in the label itself, not an "&"
        # mnemonic. Ctrl+O is a real, working shortcut (registered on the
        # File menu's "Open Doc&ument..." item), but without this the
        # button carried no accessible hint of its own at all, so NVDA
        # announced nothing extra when landing on it via Tab - unlike
        # OK/OCR Entire Document elsewhere on this panel, whose "&"
        # mnemonics DO get spoken. Plain text sidesteps that
        # inconsistency: it's always spoken, and unlike another "&O" it
        # can't collide with any other control's own mnemonic elsewhere
        # in the attached menu bar (see the comment in _build_menu on
        # exactly that kind of collision).
        self.upload_btn = wx.Button(panel, label="Open Document (Ctrl+O)")
        self.upload_btn.SetName("Open Document (Ctrl+O)")
        self.upload_btn.Bind(wx.EVT_BUTTON, self.on_upload)
        upload_row.Add(self.upload_btn, 0, wx.ALL, 8)

        self.view_saved_btn = wx.Button(panel, label="View Saved Documents")
        self.view_saved_btn.SetName("View Saved Documents")
        self.view_saved_btn.Bind(wx.EVT_BUTTON, self.on_view_saved_documents)
        upload_row.Add(self.view_saved_btn, 0, wx.ALL, 8)

        # Move Up / Move Down live in the Menu only (see move_up_item/
        # move_down_item in _build_menu) - not as buttons here on the
        # main interface. See on_move_page_up/_move_current_page for
        # the actual reordering logic; the handlers themselves already
        # no-op gracefully with a spoken explanation for a PDF or when
        # no document is open.

        self.display_mode_label = wx.StaticText(panel, label="Progress Report:")
        upload_row.Add(self.display_mode_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)
        upload_row.Add(self._create_display_mode_combo(panel), 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)

        main_sizer.Add(upload_row, 0)

        # --- Range selection row (hidden until a PDF is loaded) ---
        self.range_panel = wx.Panel(panel)
        range_sizer = wx.BoxSizer(wx.HORIZONTAL)

        from_label = wx.StaticText(self.range_panel, label="&From page:")
        self.from_ctrl = wx.TextCtrl(self.range_panel, name="From page", style=wx.TE_PROCESS_ENTER)
        to_label = wx.StaticText(self.range_panel, label="&To page:")
        self.to_ctrl = wx.TextCtrl(self.range_panel, name="To page", style=wx.TE_PROCESS_ENTER)

        # Digits-only restriction on both fields. An earlier version of
        # this used validator=wx.TextValidator(wx.FILTER_DIGITS), which
        # turned out not to exist in every wxPython build ("module 'wx'
        # has no attribute 'TextValidator'" - that class isn't part of
        # wxPython Phoenix's public API the way it is in some other wx
        # bindings). _restrict_to_digits below is a plain event-based
        # replacement that works on any wxPython 4.x install: EVT_CHAR
        # blocks a non-digit keystroke before it's even inserted, and
        # EVT_TEXT catches anything that still slips through some other
        # way (e.g. pasting non-digit text) and strips it back down to
        # digits-only immediately after.
        self._restrict_to_digits(self.from_ctrl)
        self._restrict_to_digits(self.to_ctrl)

        # "Reading method" - OCR with Gemini / OCR with Tesseract / Open
        # without OCR. Created here, right after To page and before the
        # Submit button, so it sits there in both the layout and the Tab
        # order. No "&" mnemonic on the label, same precedent as the
        # buttons below (see ok_btn's history).
        self.ocr_method_label = wx.StaticText(self.range_panel, label="Reading method:")
        self._create_ocr_method_combo(self.range_panel)

        # Enter in either field submits the range directly - this is a
        # plain per-control text event, completely unrelated to Windows'
        # Alt-mnemonic handling (there is none here - see on_char_hook's
        # docstring), so it's fully dependable regardless of what has
        # focus on this panel.
        self.from_ctrl.Bind(wx.EVT_TEXT_ENTER, self.on_ok_range)
        self.to_ctrl.Bind(wx.EVT_TEXT_ENTER, self.on_ok_range)

        # "(F6)" here is plain label text, not a "&" mnemonic - F6 (see
        # nav_script / on_char_hook / _build_menu's "Select Page
        # Range...\tF6" accelerator) is the shortcut that's actually
        # reliable for this button, unlike Alt+O - see the removed
        # "(Alt+O)" hint's history: tried five different ways, none
        # worked, one made the app sluggish. This button's own "\t"
        # can't be used the way a menu item's can (wx.Button has no
        # built-in accelerator-text column), so the hint is just
        # appended to the label text instead.
        #
        # Deliberately NOT labelled "OK" - NVDA's speech engine often
        # spells a short two-letter word like that out letter-by-letter
        # ("O... K...") rather than pronouncing it as a word, which
        # sounds exactly like a second, unwanted shortcut hint stacked
        # right next to the real "(F6)" one - that's what was actually
        # being heard as a leftover "Alt+O" shortcut, not any real
        # accelerator (there isn't one left anywhere on this button -
        # see the comment above). "Submit" reads unambiguously as one
        # whole word instead.
        self.ok_btn = wx.Button(self.range_panel, label="Submit (F6)")
        self.ok_btn.Bind(wx.EVT_BUTTON, self.on_ok_range)

        # Same reasoning as ok_btn just above, for F9 (see
        # _build_menu's "OCR Entire Document\tF9" accelerator).
        #
        # Deliberately NOT labelled starting with "OCR" - same root
        # cause as ok_btn's "OK" -> "Submit" rename just above: NVDA's
        # speech engine spells an acronym like "OCR" out letter-by-
        # letter ("O... C... R...") rather than pronouncing it as a
        # word, and that leading "O" sound - immediately followed by
        # the real "(F9)" hint later in the same label - was being
        # heard as a second, unwanted shortcut. There is no actual
        # accelerator left on this button beyond F9 (see MSWWindowProc/
        # on_char_hook's own history on ok_btn above). "Process" reads
        # as one unambiguous word instead.
        self.entire_btn = wx.Button(self.range_panel, label="Process Entire Document (F9)")
        self.entire_btn.Bind(wx.EVT_BUTTON, self.on_ocr_entire)

        # "Refine Images" - only meaningful for an image-sourced
        # document (see on_refine_images), but left visible rather
        # than hidden/shown per document type: this whole panel is
        # only ever shown once a document IS open, and pressing this
        # while a PDF is open just gives a short, harmless spoken
        # explanation instead of doing anything - simpler than
        # tracking yet another show/hide state through every place
        # self.pdf can change.
        # Same reasoning as ok_btn/entire_btn just above - no "&"
        # mnemonic in the label (same NVDA-announcement precedent),
        # F5 as the reliable keyboard shortcut instead (see
        # on_char_hook's F6/F9 block and MSWWindowProc's "R" case
        # just below it for the same treatment).
        self.refine_btn = wx.Button(self.range_panel, label="Refine Images (F5)")
        self.refine_btn.Bind(wx.EVT_BUTTON, self.on_refine_images)

        # "Add Another Image..." - a plain, always mouse-clickable way
        # to append one more image page onto an image-sourced document
        # (see _append_image_pages), sitting right here on the SAME
        # panel Refine Images/Submit/Process Entire Document are on -
        # a guaranteed-reliable alternative to the Ctrl+O keyboard
        # shortcut for exactly this action, in case Ctrl+O itself
        # isn't reaching this app at all in a given moment (e.g. if
        # this window doesn't currently hold genuine OS keyboard
        # focus - see _force_real_foreground's own docstring for why
        # that can happen, most commonly right after launching via a
        # terminal, where the terminal window itself can still hold
        # focus rather than this app). Just calls on_upload directly -
        # the exact same handler Ctrl+O and the File menu's Open
        # Document item both already use, so behavior is identical to
        # either of those, just reachable by mouse alone.
        self.add_image_btn = wx.Button(self.range_panel, label="Add Another Image (Ctrl+O)")
        self.add_image_btn.Bind(wx.EVT_BUTTON, self.on_upload)

        for w in (from_label, self.from_ctrl, to_label, self.to_ctrl,
                  self.ocr_method_label, self.ocr_method_combo,
                  self.ok_btn, self.entire_btn,
                  self.refine_btn, self.add_image_btn):
            range_sizer.Add(w, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 6)

        self.range_panel.SetSizer(range_sizer)
        main_sizer.Add(self.range_panel, 0, wx.EXPAND)
        self.range_panel.Hide()

        # --- Processing progress label ---
        # In Voice Mode, shows just the bare percentage; in Text Mode,
        # shows "OCR in Progress, N%" or similar - see
        # _set_progress_display / _hide_progress_display.
        self.progress_label = wx.StaticText(panel, label="")
        main_sizer.Add(self.progress_label, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        # --- Content view (WebView = real browser, gives NVDA native browse mode) ---
        # The backend is requested EXPLICITLY (rather than letting wx pick
        # whatever's "available") so that if the WebView2 Runtime somehow
        # isn't properly detected in a PyInstaller-built exe - which would
        # otherwise silently fall back to a much older, less capable
        # backend with genuinely different (worse) keyboard-focus
        # behaviour - that shows up as a clear, honest error right away
        # instead of a mysterious "need to press Tab first" symptom with
        # no obvious cause.
        edge_available = webview.WebView.IsBackendAvailable(webview.WebViewBackendEdge)
        if not edge_available:
            wx.MessageBox(
                "The Microsoft Edge WebView2 Runtime was not detected on "
                "this machine (or wasn't found by this build of the app). "
                "Page content and keyboard navigation may not work "
                "correctly without it.\n\n"
                "Please install it from:\n"
                "https://developer.microsoft.com/microsoft-edge/webview2/",
                "WebView2 Runtime not found", wx.OK | wx.ICON_WARNING,
            )
        self.web_view = webview.WebView.New(
            panel, backend=webview.WebViewBackendEdge if edge_available else ""
        )
        self.web_view.Bind(webview.EVT_WEBVIEW_NAVIGATING, self.on_webview_navigating)
        self.web_view.Bind(webview.EVT_WEBVIEW_LOADED, self.on_webview_loaded)
        main_sizer.Add(self.web_view, 1, wx.EXPAND | wx.ALL, 8)
        self._show_raw_html(
            "<html><body><p>Upload a PDF to begin.</p></body></html>", ""
        )
        # Hidden until real page content is ready to show (see go_to_page
        # / start_ocr) - a hidden window is automatically skipped in Tab
        # order, which is what actually matters here: WebView2 is a
        # native browser control that, the moment it holds real OS
        # keyboard focus, silently swallows keys - including plain
        # function keys like F6/F9, not just Alt combinations (see
        # close_current_document's comment on this same WebView2
        # behaviour) - before EVT_CHAR_HOOK ever sees them. Keeping it
        # out of the tab order on every screen that doesn't actually
        # have real content yet is what makes those shortcuts reliable.
        self.web_view.Hide()

        panel.SetSizer(main_sizer)

    def on_nav_next(self, event):
        self.go_to_relative(+1)

    def on_nav_prev(self, event):
        self.go_to_relative(-1)

    def on_move_page_up(self, event):
        self._move_current_page(-1)

    def on_move_page_down(self, event):
        self._move_current_page(+1)

    def _move_current_page(self, direction: int):
        """Swaps the currently-displayed page with the one immediately
        before (direction=-1, "Move Up") or after (direction=+1, "Move
        Down") it in the document's page order - the fix for a
        multi-image selection that didn't come out in the intended
        reading order (e.g. Ctrl+A-selecting every file in a folder
        doesn't guarantee the order they arrive in matches the order
        the pages should read in).

        Only meaningful for an image-sourced document - a PDF's own
        page order isn't something this button changes. Refuses to
        run while OCR is actively in progress, same reasoning as
        _append_image_pages's own guard: swapping which image a page
        number points to while a background OCR call for that exact
        page number is mid-flight could let that result land on the
        WRONG page once the swap and the OCR call both finish."""
        if not isinstance(self.pdf, ImageDocument):
            self.announce("Move Up and Move Down only apply to image files, not a PDF.")
            return
        if self.current_page is None:
            self.announce("Open a page first.")
            return
        if self._ocr_running:
            self.announce("Please wait for the current OCR to finish before reordering pages.")
            return

        other = self.current_page + direction
        if other < 1 or other > self.pdf.page_count:
            self.announce("This page can't be moved any further in that direction.")
            return

        a, b = self.current_page, other
        self.pdf.swap_pages(a, b)

        # Any already-OCR'd content for these two page numbers needs to
        # trade places right along with the underlying images - the
        # text that was read FROM position b now belongs at position a,
        # and vice versa, or the display would show OCR'd text that no
        # longer matches the image now sitting at that page number.
        html_a = self.pages_html.pop(a, None)
        html_b = self.pages_html.pop(b, None)
        if html_b is not None:
            self.pages_html[a] = html_b
        if html_a is not None:
            self.pages_html[b] = html_a

        # The continuous reading document on screen still has the old order.
        self._combined_pages = None

        word = "up" if direction < 0 else "down"
        self.announce(f"Moved page {a} {word}, swapping places with page {b}.")
        # go_to_page re-displays whichever page number is passed using
        # whatever's now in self.pages_html for it (already updated
        # above) - jumping to `b` follows the moved page to its new
        # position, the same way the physical photo just "moved" from
        # the user's point of view.
        self.go_to_page(b)

    def on_nav_first(self, event):
        if self.range_from is None:
            self.announce("No document has been processed yet.")
            return
        self.go_to_page(self.range_from)

    def on_nav_last(self, event):
        """Jumps to the last page that's actually READY, not necessarily
        self.range_to - if OCR is still working through the range (e.g.
        it's currently up to page 3 of a 1-20 range), this goes to page 2
        (the current frontier), not page 20 (which isn't ready and would
        just say "still being processed"). Once OCR finishes, the last
        ready page and self.range_to are the same thing anyway."""
        if not self.pages_html:
            self.announce("No document has been processed yet.")
            return
        self.go_to_page(max(self.pages_html.keys()))

    def open_go_to_page_dialog(self):
        """F8 (and the Navigate menu's 'Go to Page...' item). Asks
        for a page number and jumps to it. go_to_page() already validates the
        number against the processed range and against whether that page
        has actually finished OCR yet, so this only needs to parse the
        input and hand it off."""
        if self.range_from is None or self.range_to is None:
            self.announce("No document has been processed yet.")
            return
        dlg = GoToPageDialog(self)
        try:
            if dlg.ShowModal() == wx.ID_OK:
                page_num = dlg.get_page_number()
                if page_num is None:
                    self.announce("Please enter a valid page number.")
                else:
                    self.go_to_page(page_num)
        finally:
            dlg.Destroy()

    def open_find_dialog(self):
        """Ctrl+Shift+F (and the Navigate menu's 'Find in Document...'
        item). Asks for a word or phrase, searches every page that has
        finished OCR so far (in page order), announces how many times it
        appears in total, then jumps to the page containing the first
        match and selects/scrolls to it within that page."""
        if self.range_from is None or self.range_to is None or not self.pages_html:
            self.announce("No document has been processed yet.")
            return
        if self._find_dialog_open:
            # Guards against a rare double-invocation (e.g. if the in-page
            # script's shortcut and the native EVT_CHAR_HOOK fallback both
            # happened to fire for the same keypress) - a second dialog
            # opening on top of/behind the first would otherwise look
            # exactly like the dialog silently doing nothing.
            return
        self._find_dialog_open = True
        try:
            dlg = FindDialog(self)
            try:
                result = dlg.ShowModal()
                if result != wx.ID_OK:
                    return
                term = dlg.get_search_term()
            finally:
                dlg.Destroy()
        finally:
            self._find_dialog_open = False

        if not term:
            self.announce("Please enter a word or phrase to search for.")
            return

        # Everything past this point is wrapped defensively: an
        # unhandled exception raised inside a wx.CallAfter-deferred
        # method (which is how this gets invoked from the keyboard
        # shortcut) can fail completely silently - no error dialog, no
        # console output (especially in a --noconsole build) - which
        # would look exactly like "nothing happens" with no clue why.
        # Surfacing it explicitly turns that into something we can
        # actually diagnose instead of guessing again.
        try:
            term_lower = term.lower()
            total_count = 0
            first_match_page = None
            for page_num in sorted(self.pages_html.keys()):
                page_text = self._strip_html_to_text(self.pages_html[page_num])
                count = page_text.lower().count(term_lower)
                if count:
                    total_count += count
                    if first_match_page is None:
                        first_match_page = page_num

            if total_count == 0:
                suffix = " among the pages processed so far" if self._ocr_running else ""
                self.announce(f'"{term}" was not found{suffix}.')
                return

            times_word = "time" if total_count == 1 else "times"
            suffix = " so far (OCR is still working on the rest of the range)" if self._ocr_running else ""
            self.announce(f'"{term}" was found {total_count} {times_word} in the document{suffix}.')

            if self.current_page == first_match_page:
                self._run_find_in_current_page(term)
            else:
                self._pending_find_term = term
                self.go_to_page(first_match_page)
        except Exception as ex:
            wx.MessageBox(
                f"Find failed with an internal error:\n\n{type(ex).__name__}: {ex}",
                "Find - error", wx.OK | wx.ICON_ERROR,
            )

    @staticmethod
    def _strip_html_to_text(page_html: str) -> str:
        """Reduce a stored page's full HTML down to plain visible text, for
        searching. Script content (the in-page nav script) is removed
        first so its JavaScript keywords never affect search counts; all
        remaining tags are then stripped and HTML entities decoded."""
        text = re.sub(r"<script.*?</script>", " ", page_html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        return html_lib.unescape(text)

    def _run_find_in_current_page(self, term: str):
        """Selects and scrolls to the first occurrence of `term` within
        the CURRENTLY DISPLAYED page, and moves NVDA's own reading cursor
        there.

        This used to call the browser's legacy window.find() API. That
        turned out to be unreliable here: window.find() is a
        non-standard API whose actual find-in-page behavior in Chromium
        is tied to the full browser's own UI (the same machinery behind
        the visible Ctrl+F find bar), which doesn't fully exist in an
        embedded WebView2 control with no browser chrome - so it could
        silently fail to do anything even when RunScript itself
        succeeded. This instead walks the page's own text nodes directly
        (document.createTreeWalker) and uses the standard Range/Selection
        APIs to select and scroll to the match.

        IMPORTANT: Selection alone is NOT enough for NVDA. Setting
        window.getSelection()'s Range only changes the browser's own
        internal/visual text selection - it does NOT move a screen
        reader's browse-mode cursor, and NVDA never announces anything
        as a result of it, however visually correct the highlight looks.
        Screen readers react to genuine ACCESSIBILITY FOCUS changes, not
        raw DOM selection changes. So the containing element is ALSO
        given a (temporary, if it didn't already have one) tabindex and
        explicitly .focus()'d - a real DOM focus change, which Chromium
        reports through its accessibility tree and which NVDA does react
        to by moving its cursor there and announcing the new content.
        This is what actually makes Find move the cursor; the
        Range/Selection above is kept only for the visible highlight it
        gives sighted/low-vision users.
        Case-insensitive, matching the counting done in open_find_dialog.
        """
        js = f"""
(function () {{
    var searchTerm = {json.dumps(term)};
    var lowerTerm = searchTerm.toLowerCase();
    var root = document.getElementById('ar-page-' + {json.dumps(self.current_page)}) || document.body;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null, false);
    var node, targetNode = null, targetIndex = -1;
    while ((node = walker.nextNode())) {{
        var idx = node.nodeValue.toLowerCase().indexOf(lowerTerm);
        if (idx !== -1) {{
            targetNode = node;
            targetIndex = idx;
            break;
        }}
    }}
    if (!targetNode) {{
        return false;
    }}
    var range = document.createRange();
    range.setStart(targetNode, targetIndex);
    range.setEnd(targetNode, targetIndex + searchTerm.length);
    var sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);

    var el = targetNode.parentElement;
    if (el) {{
        if (el.scrollIntoView) {{
            el.scrollIntoView({{block: 'center'}});
        }}
        // The actual fix for NVDA's cursor: a real focus change, not
        // just a DOM selection change (see docstring above).
        var addedTabIndex = !el.hasAttribute('tabindex');
        if (addedTabIndex) {{
            el.setAttribute('tabindex', '-1');
        }}
        el.focus({{preventScroll: true}});
    }}
    return true;
}})();
"""
        try:
            result = self._run_script(js)
        except Exception as ex:
            self.announce(
                f"Found the count, but could not move to it on the page "
                f"({type(ex).__name__}: {ex})."
            )
            return

        # RunScript can fail, or succeed while our own JS logic reports it
        # didn't find the term on THIS page (shouldn't normally happen
        # since we already confirmed a match exists here via Python's own
        # text search, but surface it rather than fail silently just in
        # case HTML-stripping and the browser's own text layout ever
        # disagree on where word boundaries fall).
        if isinstance(result, tuple) and len(result) == 2:
            success, js_return = result
            found = js_return not in (False, "false", None, "")
            if not success or not found:
                self.announce(
                    f"Found the count, but the page reported it could not "
                    f"locate \"{term}\" to move to it."
                )

    def on_char_hook(self, event):
        """Fallback handling for native-control focus only (F1, F7, F8,
        Ctrl+Shift+F, Ctrl+W, Ctrl+S, Ctrl+Q).

        Next/previous/first/last page, Ctrl+W, Ctrl+S, Ctrl+Q,
        F1, F7, F8, and Ctrl+Shift+F are all PRIMARILY handled by build_page_html's
        in-page script instead, not here. EVT_CHAR_HOOK does not fire reliably for ANY key while the
        WebView2 document view has real keyboard focus - which is where
        focus sits for nearly the whole time you're reading, in both
        `python main.py` and the built .exe - so this method only matters
        for the rare case focus is on a native wx control (e.g. before any
        page has loaded yet).

        Ctrl+Home and Ctrl+End are deliberately NOT handled anywhere in
        this app (not here, not in the in-page script): NVDA itself
        reserves them as its own universal "go to start/end of document"
        command whenever it's reading a document, intercepting them before
        either the browser or this app ever sees them. No technique on our
        side can override that, so first/last page use Ctrl+Shift+Page
        Up/Page Down instead (see build_page_html), which NVDA does not
        reserve.

        The OK and OCR Entire Document buttons: Alt+O / Alt+E are
        attempted at a lower level (see MSWWindowProc below), but after
        three different techniques for those two specific shortcuts have
        each failed in real testing, this method also adds reliable
        alternatives that use the exact same well-proven mechanism as
        F8/Ctrl+W/Ctrl+Shift+F above, so at least one guaranteed path
        exists regardless of whether Alt+O/Alt+E ever pan out:
          - F6 triggers OK / submits the page range (parallel to F9
            below and F8 for Go to Page - no modifier key at all, so
            none of the Alt-specific OS behaviour documented in
            MSWWindowProc applies to it).
          - F9 triggers OCR Entire Document (parallel to F8 for Go to
            Page - no modifier key at all, so none of the Alt-specific
            OS behaviour documented in MSWWindowProc applies to it).
          - Ctrl+Enter triggers OK/submit the range from anywhere on
            this screen (Enter alone already does this too, but only
            while focus is actually inside the From/To fields - see
            _build_ui).
        Tab + Enter/Space always works on both buttons regardless of any
        of this, with no dependency on Alt-key handling at all.

        Every other key is passed through untouched via event.Skip(), so
        normal typing, NVDA browse-mode commands, and everything else are
        unaffected.
        """
        keycode = event.GetKeyCode()
        if event.ControlDown() or wx.WXK_F1 <= keycode <= wx.WXK_F12:
            self._mark_user_command()
        no_mods = not event.ControlDown() and not event.AltDown() and not event.ShiftDown()
        ctrl_only = event.ControlDown() and not event.AltDown() and not event.ShiftDown()
        ctrl_shift_only = event.ControlDown() and event.ShiftDown() and not event.AltDown()

        if no_mods and keycode == wx.WXK_F8:
            self.open_go_to_page_dialog()
            return

        if ctrl_shift_only and keycode == ord('F'):
            self.open_find_dialog()
            return

        if ctrl_only and keycode == ord('W'):
            self.close_current_document()
            return

        if ctrl_only and keycode == ord('S'):
            self.on_export_document(None)
            return

        if ctrl_only and keycode == ord('Q'):
            self.on_ask_document(None)
            return

        if no_mods and keycode == wx.WXK_F7:
            self.on_speak_progress(None)
            return

        if no_mods and keycode == wx.WXK_F1:
            self.on_open_help(None)
            return

        # Reliable alternatives to Alt+O / Alt+E, added after three
        # different attempts at making the real Alt+O/Alt+E shortcuts
        # work all failed in real testing (see MSWWindowProc's docstring
        # for the full history). These use the exact same mechanism
        # already proven solid for F8/Ctrl+W/Ctrl+Shift+F above, so they
        # should work today regardless of whether MSWWindowProc's
        # lower-level attempt at the real Alt+O/Alt+E ever does.
        if no_mods and keycode == wx.WXK_F6:
            if self.range_panel.IsShown() and self.ok_btn.IsShown():
                self.on_ok_range(None)
                return

        if no_mods and keycode == wx.WXK_F9:
            if self.range_panel.IsShown() and self.entire_btn.IsShown():
                self.on_ocr_entire(None)
                return

        if no_mods and keycode == wx.WXK_F5:
            if self.range_panel.IsShown() and self.refine_btn.IsShown():
                self.on_refine_images(None)
                return

        # F2/F3 - Move Up/Move Down (see nav_script's own comment on
        # why these exist as a backup for Ctrl+Shift+Up/Down). Not
        # gated on range_panel being shown - unlike F5/F6/F9 above,
        # which only ever matter during that pre-OCR panel, moving a
        # page is meant to work any time a document is being read, and
        # on_move_page_up/_move_current_page already handle "nothing
        # to do here" cases gracefully on their own.
        if no_mods and keycode == wx.WXK_F2:
            self.on_move_page_up(None)
            return

        if no_mods and keycode == wx.WXK_F3:
            self.on_move_page_down(None)
            return

        # F4 - Report Page Number (see on_report_page_number's own
        # docstring on why this exists instead of relying on NVDA's
        # native Insert+T). Ungated like F2/F3 just above, for the
        # same reason - meant to work any time a document is open, not
        # just during range_panel.
        if no_mods and keycode == wx.WXK_F4:
            self.on_report_page_number(None)
            return

        if ctrl_only and keycode in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if self.range_panel.IsShown() and self.ok_btn.IsShown():
                self.on_ok_range(None)
                return

        # Escape cancels the "Select Page Range..." CONTINUATION overlay
        # (see on_ok_range's own docstring) - range_panel re-shown on top
        # of a document that's already being read, offering a range to
        # OCR next. Deliberately scoped to ONLY that case
        # (self.current_page is not None): the very first, pre-OCR range
        # screen has no document underneath it to "cancel back to", so
        # Escape is left alone there. This just hides the panel and
        # returns focus to the reading pane - nothing is submitted, no
        # OCR is started, exactly as if "Select Page Range..." had never
        # been activated.
        if no_mods and keycode == wx.WXK_ESCAPE:
            if self.range_panel.IsShown() and self.current_page is not None:
                self.range_panel.Hide()
                self.Layout()
                self.web_view.SetFocus()
                self.announce("Cancelled. Continuing to read the document.")
                return

        event.Skip()

    # Windows constants for MSWWindowProc below - not exposed by wx itself.
    _WM_SYSCOMMAND = 0x0112
    _SC_KEYMENU = 0xF100

    def MSWWindowProc(self, msg, wParam, lParam):
        """Low-level intercept for Alt+O / Alt+E, underneath everything
        wx itself offers.

        CAVEAT: this is a best-effort attempt, not a confirmed fix. Three
        higher-level techniques were tried for these two shortcuts
        before this one, and every single one failed in real testing:
          1. A File-menu item with "\\tAlt+O" accelerator text.
          2. A wx.AcceleratorTable entry pointing straight at the
             button's own ID, plus an EVT_MENU binding for it.
          3. An explicit EVT_CHAR_HOOK handler for Alt+O/Alt+E.
        This overrides MSWWindowProc itself to go one level lower still
        - but wxPython (Phoenix) does not consistently document or
        guarantee that this particular virtual method is hookable from
        pure Python subclasses the way it is in native C++ wxWidgets, so
        it's possible this override is never actually invoked at all
        (silently doing nothing, with no error) rather than being
        invoked and still losing the race. If Alt+O/Alt+E still don't do
        anything at all after this change, that's the likely explanation
        - see on_char_hook's F9 / Ctrl+Enter fallbacks just above, which
        use an entirely different, already-proven mechanism instead and
        don't depend on this method working.

        The common thread: this app has a real, attached wx.MenuBar (for
        Ctrl+O, Alt+F4, and general discoverability), and the moment a
        window has ANY menu bar, Windows treats every Alt+<letter>
        combination - whether or not it matches anything in that menu -
        as a "keyboard menu mnemonic search" at the OS level, resolved
        via a raw WM_SYSCOMMAND/SC_KEYMENU message sent straight to this
        frame's native window procedure. That happens BEFORE wx ever
        gets a chance to turn it into an accelerator lookup, an
        EVT_MENU, or an EVT_CHAR_HOOK event - so all three previous
        attempts were really just racing something that had already
        finished by the time any of that code ran.

        This intercepts that exact native message instead of anything
        wx-level. Per MSDN, WM_SYSCOMMAND's lParam holds the mnemonic
        character code when SC_KEYMENU was triggered by Alt+<letter>
        (and is 0 for a bare Alt or F10 press, which this deliberately
        leaves alone - see open_popup_menu / the in-page script, which
        already handle bare Alt on their own). Matching 'O' or 'E' here
        and calling the button's own handler directly, then swallowing
        the message (returning 0 instead of falling through to
        DefWindowProc), is what finally stops Windows from just
        discarding it as "no menu item found for that letter"."""
        if (
            msg == self._WM_SYSCOMMAND
            and (wParam & 0xFFF0) == self._SC_KEYMENU
            and (lParam & 0xFFFF)
        ):
            mnemonic = chr(lParam & 0xFFFF).upper()
            if mnemonic == "O" and self.range_panel.IsShown() and self.ok_btn.IsShown():
                wx.CallAfter(self.on_ok_range, None)
                return 0
            if mnemonic == "E" and self.range_panel.IsShown() and self.entire_btn.IsShown():
                wx.CallAfter(self.on_ocr_entire, None)
                return 0
            if mnemonic == "R" and self.range_panel.IsShown() and self.refine_btn.IsShown():
                wx.CallAfter(self.on_refine_images, None)
                return 0
        return super().MSWWindowProc(msg, wParam, lParam)

    # ------------------------------------------------------ announcements

    def _mark_user_command(self):
        """Called whenever the person has just pressed one of the app's
        shortcuts. For the next moment, announce() first stops whatever NVDA
        is reading so the answer is heard straight away. Announcements that
        nobody asked for (OCR progress, "Please wait") never interrupt."""
        self._interrupt_until = time.monotonic() + 1.5

    def announce(self, message: str, interrupt=None, background: bool = False):
        """Speak via NVDA controller client if available; always mirror to status bar.

        Whatever the person has just asked for is spoken AT ONCE: NVDA is told
        to stop reading first (NVDA's controller only queues new text behind
        what it is already saying, so without this an answer would be heard
        only after the current line finished). Only background messages nobody
        asked for right now - OCR progress, "Please wait", "OCR complete" -
        pass background=True and wait their turn instead of cutting reading off."""
        if interrupt is None:
            interrupt = not background
        if interrupt or time.monotonic() < vars(self).get("_interrupt_until", 0.0):
            _nvda_cancel_speech()
        nvda_speech.speak(message)
        self.SetStatusText(message)

    # ------------------------------------------------------------- setup

    def ensure_api_key(self):
        key = config_manager.get_api_key()
        if key:
            return
        self.prompt_for_api_key(first_run=True)

    def prompt_for_api_key(self, first_run=False):
        dlg = ApiKeyDialog(self, config_manager.get_api_key())
        if dlg.ShowModal() == wx.ID_OK:
            key = dlg.get_key()
            if key:
                config_manager.set_api_key(key)
                self.announce("Gemini API key saved.")
            elif first_run:
                self.announce(
                    "No API key entered. You can add one later from File, Change Gemini API Key."
                )
        dlg.Destroy()

    def on_change_key(self, event):
        self.prompt_for_api_key()

    def prompt_for_tesseract_path(self):
        """Set Tesseract OCR Path... - lets the user point directly at
        tesseract.exe when pdf_processor.configure_tesseract's own
        automatic detection didn't find it (see TesseractPathDialog's
        own docstring for the common reasons why). Re-runs detection
        immediately with the new path and reports the result right
        away, rather than leaving the user to find out only the next
        time they try a scanned page in Offline Mode."""
        dlg = TesseractPathDialog(self, config_manager.get_tesseract_path())
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.get_path()
        finally:
            dlg.Destroy()

        if path and not os.path.isfile(path):
            wx.MessageBox(
                f"This file doesn't exist:\n\n{path}\n\nPlease browse to the real "
                "tesseract.exe, or leave the field blank to use automatic detection.",
                "File not found", wx.OK | wx.ICON_ERROR, self,
            )
            return

        config_manager.set_tesseract_path(path)
        pdf_processor.configure_tesseract(path)

        if pdf_processor.is_local_ocr_available():
            self.announce("Tesseract OCR path saved. Local OCR is ready to use.")
        elif path:
            self.announce(
                "Tesseract OCR path saved, but that file doesn't seem to be a working "
                "Tesseract install. Scanned pages in Offline Mode will still fail until "
                "this is fixed."
            )
        else:
            self.announce(
                "Tesseract path cleared. Automatic detection didn't find a working "
                "Tesseract install either - scanned pages in Offline Mode will need it "
                "set manually."
            )

    def on_set_tesseract_path(self, event):
        self.prompt_for_tesseract_path()

    def prompt_for_ocr_language(self):
        """Set Offline OCR Language... - lets the user tell local
        Tesseract OCR what script/language to expect on scanned pages
        (see config_manager.get_ocr_language/set_ocr_language and
        OcrLanguageDialog's own docstring for why this matters so
        much - it's the most common cause of poor-looking Offline
        Mode OCR results, not a Tesseract quality problem)."""
        dlg = OcrLanguageDialog(self)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            lang = dlg.get_language()
        finally:
            dlg.Destroy()

        config_manager.set_ocr_language(lang)
        self.announce(f'Offline OCR language set to "{lang}".')

    def on_set_ocr_language(self, event):
        self.prompt_for_ocr_language()

    def _fast_model_hint(self) -> str:
        """One sentence, spoken at most once per language per session, when
        the document was just read with local OCR using the QUICK language
        model for an Indic language - which makes noticeably more mistakes
        (on a test page it read "ট্রেন" as "টন") and which a blind user has no
        way to notice. Returns "" when there is nothing to say."""
        used = getattr(self.pdf, "last_ocr_language", "") or ""
        for code in used.split("+"):
            if code and code != "eng" and code not in self._fast_hint_shown \
                    and pdf_processor.ocr_model_is_fast(code):
                self._fast_hint_shown.add(code)
                return (f"The {pdf_processor.language_name(code)} OCR data on this computer is the "
                        f"quick version, which makes more mistakes. For better accuracy, open "
                        f"Preference, then Download Accurate OCR Data.")
        return ""

    @_guarded("downloading the OCR data")
    def on_download_accurate_ocr(self, event):
        """Preference > Download Accurate OCR Data... - fetches the accurate
        ("best") Tesseract language model for a language into the app's own
        data folder (see pdf_processor.download_accurate_language). The
        download runs in the background, with spoken progress; it is
        used automatically from then on, with no restart."""
        _ensure_foreground_for_dialog(self)
        if not pdf_processor.is_local_ocr_available():
            wx.MessageBox(
                "Tesseract OCR was not found on this computer, so there is nothing to improve yet. "
                "Install it, or set its location under Preference, Set Tesseract OCR Path.",
                "Download Accurate OCR Data", wx.OK | wx.ICON_WARNING)
            return
        if not _has_internet_connection():
            wx.MessageBox("Downloading needs an internet connection, and none was found.",
                          "Download Accurate OCR Data", wx.OK | wx.ICON_WARNING)
            return
        languages = pdf_processor.ACCURATE_LANGUAGES
        names = [f"{name} ({'accurate data already installed' if not pdf_processor.ocr_model_is_fast(code) and code in pdf_processor.get_available_languages() else 'quick data in use' if pdf_processor.ocr_model_is_fast(code) else 'not installed'})"
                 for code, name in languages]
        dlg = wx.SingleChoiceDialog(self, "Download accurate OCR data for which language?",
                                    "Download Accurate OCR Data", names)
        try:
            dlg.SetSelection(0)   # Bengali
            if dlg.ShowModal() != wx.ID_OK:
                return
            code, name = languages[dlg.GetSelection()]
        finally:
            dlg.Destroy()
        if wx.MessageBox(
                f"Download the accurate {name} OCR data now?\n\nIt is about 6 to 13 megabytes. "
                f"It reads text more correctly than the quick version that usually comes with "
                f"Tesseract, and is used automatically afterwards.",
                "Download Accurate OCR Data", wx.YES_NO | wx.ICON_QUESTION) != wx.YES:
            return

        self.announce(f"Downloading accurate {name} OCR data. Please wait.")
        marks = set()

        def progress(pct):
            step = pct // 25 * 25
            if step in (25, 50, 75) and step not in marks:
                marks.add(step)
                wx.CallAfter(self.announce, f"{step} percent downloaded.")

        def worker():
            try:
                pdf_processor.download_accurate_language(code, progress)
                wx.CallAfter(self.announce,
                             f"Accurate {name} OCR data is installed and will be used from now on.")
            except Exception as ex:
                wx.CallAfter(wx.MessageBox,
                             f"The accurate {name} OCR data could not be downloaded:\n\n"
                             f"{type(ex).__name__}: {ex}",
                             "Download Accurate OCR Data", wx.OK | wx.ICON_ERROR)

        threading.Thread(target=worker, daemon=True).start()

    def prepare_for_update(self) -> bool:
        """The person chose to install an update: ask about unsaved work NOW
        (a document, bookmarks). False means they chose Cancel, so the update
        must not go ahead. True: from here on, closing the program does not
        ask anything, so the installer can replace the files."""
        if not self._maybe_save_before_closing():
            return False
        self._closing_for_update = True
        return True

    def cancel_update_close(self):
        """The update did not go ahead: closing asks about unsaved work again."""
        self._closing_for_update = False

    def on_check_for_updates(self, event):
        """Check for &Updates... - manual, on-demand check (silent=False,
        so the user always gets SOME result: the update dialog, an
        explicit "you're up to date" dialog, or a plain-language error
        - see update_checker.check_for_updates for exactly why)."""
        update_checker.check_for_updates(self, APP_VERSION, silent=False)

    def on_toggle_auto_check_updates(self, event):
        """Automatically Check for Updates on Startup - a checkable menu
        item (see config_manager.get_auto_check_updates/
        set_auto_check_updates). event.IsChecked() reflects the menu
        item's new state, which wx has already flipped by the time this
        handler runs - just persist it and let the user know, same
        pattern as the other toggle handlers."""
        enabled = event.IsChecked()
        config_manager.set_auto_check_updates(enabled)
        if enabled:
            self.announce("AuraReader will now check for updates automatically on startup.")
        else:
            self.announce(
                "AuraReader will no longer check for updates automatically on startup. You "
                "can still check any time from the Check for Updates menu item."
            )

    def on_speak_progress(self, event):
        """F7 (and the File menu / popup menu's "Speak Progress" item) -
        on-demand check-in that ALWAYS speaks the current progress as
        plain NVDA speech - "Document processed, N percent" - using the
        same percentage shown on the last OCR'd page (see
        _ocr_progress_percent). Always available, and always works
        regardless of which Progress Report mode (see
        _on_display_mode_changed) is currently selected - that setting
        only affects automatic feedback at the start of OCR, never this
        shortcut."""
        if self.range_from is None or self.range_to is None:
            self.announce("OCR hasn't been started yet.")
            return

        percent = self._ocr_progress_percent()
        self.announce(f"Document processed, {percent} percent.")

    # ------------------------------------------------------------ ask about document

    def _document_plain_text(self) -> str:
        """Plain text of every page that's finished OCR so far, in
        page order, HTML tags stripped - the context sent to Gemini
        for "Ask About Document..." (see gemini_ocr.ask_about_document,
        which further truncates this to its own character limit)."""
        parts = []
        for page_num in sorted(self.pages_html.keys()):
            plain = re.sub(r"<[^>]+>", " ", self.pages_html[page_num])
            plain = html_lib.unescape(plain)
            plain = re.sub(r"\s+", " ", plain).strip()
            if plain:
                parts.append(plain)
        return "\n\n".join(parts)

    def prompt_for_document_question(self):
        """Ask About Document... - lets the user ask a free-form
        question about the current document and get an answer
        grounded in its own OCR'd text (see gemini_ocr.ask_about_document).
        Online-only: requires an internet connection and the same
        Gemini API key OCR itself uses, with no offline equivalent."""
        if not self.pages_html:
            self.announce("There's no OCR'd content to ask about yet.")
            return

        api_key = config_manager.get_api_key()
        if not api_key:
            wx.MessageBox(
                "No Gemini API key is set. Please add one first.",
                "API key required", wx.OK | wx.ICON_WARNING,
            )
            self.prompt_for_api_key()
            api_key = config_manager.get_api_key()
            if not api_key:
                return
        model_name = config_manager.get_model_name()

        _ensure_foreground_for_dialog(self)
        dlg = AskQuestionDialog(self)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            question = dlg.get_question()
        finally:
            dlg.Destroy()

        if not question:
            self.announce("No question entered.")
            return

        self.announce("Asking about the document...")
        document_text = self._document_plain_text()
        thread = threading.Thread(
            target=self._ask_worker, args=(question, document_text, api_key, model_name),
            daemon=True,
        )
        thread.start()

    def _ask_worker(self, question: str, document_text: str, api_key: str, model_name: str):
        """Runs in a background thread - a live Gemini call would
        otherwise freeze the UI for as long as it takes to respond."""
        try:
            answer = ask_about_document(question, document_text, api_key, model_name)
            if not answer:
                answer = "No answer was returned."
        except Exception as ex:
            wx.CallAfter(self._on_answer_error, question, ex)
            return
        wx.CallAfter(self._on_answer_ready, question, answer)

    def _on_answer_ready(self, question: str, answer: str):
        self.announce("Answer ready.", background=True)
        self._ask_conversation.append((question, answer))
        _ensure_foreground_for_dialog(self)
        dlg = AskAnswerDialog(self, self._ask_conversation)
        try:
            dlg.ShowModal()
            ask_again = dlg.ask_again
        finally:
            dlg.Destroy()
        if ask_again:
            self.prompt_for_document_question()

    def _on_answer_error(self, question: str, ex: Exception):
        _ensure_foreground_for_dialog(self)
        wx.MessageBox(
            f"Could not get an answer:\n\n{type(ex).__name__}: {ex}",
            "Ask About Document failed", wx.OK | wx.ICON_ERROR, self,
        )

    def on_ask_document(self, event):
        self.prompt_for_document_question()

    # ------------------------------------------------------------ upload

    # Wildcard for the Open Document file picker - PDF plus every
    # image extension ImageDocument accepts (see pdf_processor's
    # IMAGE_EXTENSIONS, the single source of truth for that list).
    _IMAGE_WILDCARD_PART = ";".join(f"*{ext}" for ext in sorted(IMAGE_EXTENSIONS))

    def on_upload(self, event):
        with wx.FileDialog(
            self, "Select a PDF or image file (or several images)",
            wildcard=(
                f"PDF and image files|*.pdf;{self._IMAGE_WILDCARD_PART}|"
                "PDF files (*.pdf)|*.pdf|"
                f"Image files|{self._IMAGE_WILDCARD_PART}"
            ),
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            paths = dlg.GetPaths()

        if len(paths) > 1:
            # More than one file was selected - only meaningful for a
            # batch of images (several photographed/scanned pages of
            # the same document opened together); a PDF can only be
            # opened one at a time, since a single .pdf file is
            # already a whole multi-page document on its own.
            extensions = {os.path.splitext(p)[1].lower() for p in paths}
            if extensions - IMAGE_EXTENSIONS:
                wx.MessageBox(
                    "When selecting more than one file, they must all be images (JPG, JPEG, "
                    "PNG, BMP, TIFF, or WEBP) - a PDF can only be opened one at a time, since "
                    "it's already a complete multi-page document by itself.",
                    "Error", wx.OK | wx.ICON_ERROR,
                )
                return
            # Sorted by filename so the pages come out in a
            # predictable, repeatable order regardless of the order
            # they were clicked in the file picker (the OS/file-dialog
            # selection order isn't reliably meaningful).
            selection = sorted(paths)
        else:
            selection = paths[0]

        # "Open a document while one is already open" is normally just
        # "replace it" (see _open_pdf_path, which closes self.pdf
        # first) - EXCEPT in two matching-type cases, where it instead
        # means "add this onto the end of what I'm already working
        # on": the currently open document is image-sourced and the
        # new selection is also image(s) (see _append_image_pages -
        # open image 1, let it OCR, Ctrl+O again for image 2 as page
        # 2, and so on), or the currently open document is a PDF and
        # the new selection is a single PDF (see _append_pdf_pages -
        # its pages continue right after the first PDF's last page).
        # Mixing types (a PDF selected while an image document is
        # open, or vice versa) always opens fresh/replaces instead -
        # there's no sensible way to append one onto the other.
        new_paths_for_check = selection if isinstance(selection, list) else [selection]
        new_selection_is_all_images = not (
            {os.path.splitext(p)[1].lower() for p in new_paths_for_check} - IMAGE_EXTENSIONS
        )
        if isinstance(self.pdf, ImageDocument) and new_selection_is_all_images:
            self._append_image_pages(selection)
            return

        if (
            isinstance(self.pdf, PDFDocument)
            and not isinstance(selection, list)
            and os.path.splitext(selection)[1].lower() == ".pdf"
        ):
            self._append_pdf_pages(selection)
            return

        self._open_pdf_path(selection)

    def _append_image_pages(self, new_paths):
        """Adds one or more newly-selected image files as additional
        page(s) on the END of the currently open image-sourced
        document (see on_upload) - the "open image 1, let it OCR,
        press Ctrl+O again to add image 2 as page 2, and so on"
        workflow. Only ever called while self.pdf is already an
        ImageDocument.

        If this document still has pages past the last one actually
        OCR'd (self.range_to < page_count - e.g. only page 1 of a
        10-page document was ever processed), those never-processed
        pages are dropped first (see ImageDocument.truncate_after) -
        otherwise the newly added page(s) would land AFTER a run of
        unprocessed placeholder pages, requiring an F6 press to work
        past each one just to reach what was just added. This is
        permanent - those pages' underlying files are removed from
        this document for good, not merely skipped over."""
        if self._ocr_running:
            self.announce("Please wait for the current OCR to finish before adding another page.")
            return

        dropped = 0
        if (self.current_page is not None and self.range_to is not None
                and self.range_to < self.pdf.page_count):
            dropped = self.pdf.truncate_after(self.range_to)

        old_count = self.pdf.page_count
        try:
            self.pdf.append_paths(new_paths)
        except Exception as ex:
            wx.MessageBox(f"Could not add this image: {ex}", "Error", wx.OK | wx.ICON_ERROR)
            return
        new_count = self.pdf.page_count
        added = new_count - old_count

        if self.current_page is None:
            # Nothing has been OCR'd/read yet - shouldn't normally
            # happen anymore now that _open_pdf_path starts OCR on
            # images immediately rather than waiting on range_panel,
            # but kept as a safe fallback in case this is ever reached
            # before that first OCR run has actually started (e.g. a
            # very fast Ctrl+O right after opening). Just extend the
            # pending range - start_ocr's own first-run/continuation
            # split (see that method) handles the rest correctly
            # either way once OCR does start.
            if hasattr(self, "to_ctrl"):
                self.to_ctrl.SetValue(str(new_count))
            self.announce("Image added.")
            return

        # Already reading - refine and OCR the newly added page(s)
        # immediately, the same way _open_pdf_path now handles the
        # very first batch of images: no range_panel, no separate
        # manual Refine Images/Submit step to remember. start_ocr's
        # own continuation path (self.current_page is already set)
        # takes care of not disturbing whatever's currently on screen.
        self.announce("Image added.")
        with wx.BusyCursor():
            self.pdf.refine_pages(list(range(old_count + 1, new_count + 1)))
        self.start_ocr(old_count + 1, new_count)

    def _append_pdf_pages(self, path):
        """Appends every page of the PDF at `path` onto the currently
        open PDF document (see PDFDocument.merge_pdf) - "import a
        second PDF, and its pages continue right after wherever the
        first PDF was actually last OCR'd" - triggered either by
        selecting another PDF via Ctrl+O while a PDF is already open
        (see on_upload) or by pasting one (see _paste_pdf). Mirrors
        _append_image_pages' page-numbering/OCR-continuation/
        truncation logic exactly, just for whole PDF pages instead of
        individual image pages - there's no Refine Images step here,
        since that's specific to photographed/scanned image pages, not
        a PDF's own precise, born-digital ones.

        If this document still has pages past the last one actually
        OCR'd (self.range_to < page_count - e.g. only page 1 of a
        10-page PDF was ever processed), those never-processed pages
        are dropped first (see PDFDocument.truncate_after) - otherwise
        the newly added PDF's pages would land AFTER a run of
        unprocessed placeholder pages, requiring an F6 press to work
        past each one just to reach what was just added. This is
        permanent - those pages are removed from this document for
        good, not merely skipped over.

        Unlike _insert_image_page (Paste Image), which inserts right
        after whatever page is currently on screen, this always
        continues from the last OCR'd page specifically (dropping
        anything un-OCR'd past it first, per above) rather than from
        wherever the user happens to be reading - a PDF's own internal
        page order is a fixed, meaningful sequence, so "add PDF 2"
        means "continue this reading session from where it actually
        left off", not "insert into the middle of PDF 1." Only ever
        called while self.pdf is already a PDFDocument.

        If the newly added PDF has MORE than one page, range_panel is
        re-revealed pre-filled with exactly that new page range,
        giving the same "Select Page Range... / Process Entire
        Document" choice a brand new multi-page PDF gets when opened
        on its own - the whole thing is never silently OCR'd just
        because it happened to arrive via append/paste rather than
        Open Document. A single added page skips that choice and OCRs
        immediately, same as a single-page document always has."""
        if self._ocr_running:
            self.announce("Please wait for the current OCR to finish before adding another document.")
            return

        dropped = 0
        if (self.current_page is not None and self.range_to is not None
                and self.range_to < self.pdf.page_count):
            dropped = self.pdf.truncate_after(self.range_to)

        old_count = self.pdf.page_count
        try:
            added = self.pdf.merge_pdf(path)
        except Exception as ex:
            wx.MessageBox(f"Could not add this PDF: {ex}", "Error", wx.OK | wx.ICON_ERROR)
            return
        new_count = self.pdf.page_count

        if self.current_page is None:
            # Nothing OCR'd/read yet (e.g. still choosing a range for
            # the first PDF, or first PDF's OCR hasn't started) - just
            # extend the pending range. start_ocr's own first-run/
            # continuation split (see that method) handles the rest
            # correctly either way once OCR does start.
            if hasattr(self, "to_ctrl"):
                self.to_ctrl.SetValue(str(new_count))
            self.announce("PDF added.")
            return

        # Already reading. If only a single page was just added, OCR
        # it immediately (there's no meaningful range to choose from
        # one page, same reasoning a single-page first-time PDF skips
        # range_panel entirely). If MORE than one page was added,
        # re-reveal range_panel pre-filled with exactly the newly
        # added pages instead of silently OCR-ing all of them - the
        # user gets the same "Select Page Range... / Process Entire
        # Document" choice for this newly appended PDF that they'd
        # have gotten if they'd opened it as a brand new document on
        # its own, rather than the whole thing being OCR'd
        # unconditionally just because it happened to be appended.
        if added > 1:
            # Shown using the newly-added PDF's OWN local page numbers
            # (1 to `added`) - exactly what a brand new standalone PDF
            # would show - rather than this document's absolute,
            # post-merge page numbers (which would start at
            # old_count + 1). self._append_range_offset records the
            # translation needed to turn whatever LOCAL range the user
            # actually submits back into the correct ABSOLUTE page
            # numbers start_ocr and self.pages_html actually operate
            # on - see on_ok_range, which is what consumes this.
            self._append_range_offset = old_count
            self.from_ctrl.SetValue("1")
            self.to_ctrl.SetValue(str(added))
            self.range_panel.Show()
            self.Layout()
            self.announce("PDF added.")
            self.from_ctrl.SetFocus()
            return

        # Exactly one page added - OCR it immediately, via the same
        # continuation mechanism _append_image_pages already uses
        # (self.current_page already set, so start_ocr extends the
        # existing range quietly in the background without disturbing
        # whatever's currently on screen).
        self.announce("PDF added.")
        self.start_ocr(old_count + 1, new_count)

    def _get_pasted_paths(self):
        """Reads the OS clipboard and returns a (paths, kind) pair to
        paste - kind is "pdf" (a single PDF file copied in File
        Explorer), "image" (one or more image files copied in File
        Explorer, or raw image data copied as a picture - a screenshot
        tool, or "Copy Image" from a browser/viewer, saved out to a
        temp PNG so it can be treated exactly like any other image
        page from that point on), or (paths=[], kind=None) if the
        clipboard has none of those, or a file list is present but
        contains neither a PDF nor any images - callers should treat
        that last case as "nothing to paste" and announce accordingly,
        not as an error.

        A copied file list containing a PDF always wins over any
        images also present in that same selection (a mixed PDF+image
        multi-select is copying two fundamentally different things at
        once - there's no single sensible destination for both in one
        paste), and only the FIRST PDF is used if more than one was
        selected, since a PDF paste always means "one whole document,
        appended as-is" (see _paste_pdf) rather than something that
        makes sense to combine several of at once the way image pages
        do."""
        if not wx.TheClipboard.Open():
            return [], None
        try:
            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_FILENAME)):
                file_data = wx.FileDataObject()
                wx.TheClipboard.GetData(file_data)
                filenames = file_data.GetFilenames()

                pdf_paths = [p for p in filenames if os.path.splitext(p)[1].lower() == ".pdf"]
                if pdf_paths:
                    return [pdf_paths[0]], "pdf"

                image_paths = [p for p in filenames if os.path.splitext(p)[1].lower() in IMAGE_EXTENSIONS]
                if image_paths:
                    return sorted(image_paths), "image"

            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)):
                bitmap_data = wx.BitmapDataObject()
                wx.TheClipboard.GetData(bitmap_data)
                bitmap = bitmap_data.GetBitmap()
                if bitmap.IsOk():
                    tmp_dir = os.path.join(tempfile.gettempdir(), "AuraReader-Pasted")
                    os.makedirs(tmp_dir, exist_ok=True)
                    dest = os.path.join(tmp_dir, f"pasted-{uuid.uuid4().hex}.png")
                    bitmap.ConvertToImage().SaveFile(dest, wx.BITMAP_TYPE_PNG)
                    return [dest], "image"
        finally:
            wx.TheClipboard.Close()
        return [], None

    def on_paste_image(self, event):
        """Ctrl+V - pastes whatever's on the clipboard: a PDF file
        copied in File Explorer (see _paste_pdf), an image file (or
        several) copied in File Explorer, or raw image data copied as
        a picture (see _insert_image_page)."""
        paths, kind = self._get_pasted_paths()
        if not paths:
            self.announce("The clipboard doesn't contain a PDF, an image, or an image file to paste.")
            return
        if kind == "pdf":
            self._paste_pdf(paths[0])
            return
        self._insert_image_page(paths)

    def _paste_pdf(self, path):
        """Pastes a PDF file copied in File Explorer - the PDF
        equivalent of _insert_image_page, but always appended onto the
        END of the currently open document (see _append_pdf_pages)
        rather than inserted after the current page - see that
        method's own docstring for why a PDF's page order is treated
        differently from a loose batch of image pages here.

        If no document is open yet, this behaves like opening a fresh
        document from the pasted PDF instead - there's nothing to
        append "after" yet. If an image-sourced document is open,
        pasting a PDF doesn't apply, for the same reason Ctrl+O
        selecting a PDF doesn't append onto an open image document
        either (see on_upload)."""
        if self._ocr_running:
            self.announce("Please wait for the current OCR to finish before pasting another document.")
            return
        if self.pdf is None:
            self._open_pdf_path(path)
            return
        if not isinstance(self.pdf, PDFDocument):
            self.announce("Pasting a PDF only applies while a PDF document is already open, not an image document.")
            return
        self._append_pdf_pages(path)

    def _insert_image_page(self, new_paths):
        """Inserts one or more image files as new page(s) right AFTER
        the page currently being viewed (self.current_page) - the
        "copy an image file in File Explorer, paste it into
        AuraReader" workflow (see on_paste_image). Pasting while
        viewing page 5 of a 10-page document inserts the new image as
        page 6, shifting the old pages 6-10 up to 7-11 - unlike
        _append_image_pages (Ctrl+O / Add Another Image), which always
        adds onto the very END regardless of what page is on screen.

        If no document is open yet, this behaves like opening a fresh
        document from the pasted image(s) instead - there's nothing to
        insert "after" yet. If a PDF is open, pasting doesn't apply -
        a PDF's page order isn't something this feature edits."""
        if self._ocr_running:
            self.announce("Please wait for the current OCR to finish before pasting another page.")
            return

        if self.pdf is None:
            self._open_pdf_path(new_paths if len(new_paths) > 1 else new_paths[0])
            return
        if not isinstance(self.pdf, ImageDocument):
            self.announce("Pasting an image only applies while an image document is already open, not a PDF.")
            return

        after_page = self.current_page if self.current_page is not None else self.pdf.page_count
        try:
            inserted = self.pdf.insert_paths(after_page, new_paths)
        except Exception as ex:
            wx.MessageBox(f"Could not paste this image: {ex}", "Error", wx.OK | wx.ICON_ERROR)
            return

        first_new, last_new = inserted[0], inserted[-1]
        shift = len(inserted)

        # Every already-OCR'd result at or after the insertion point
        # needs to move up by `shift` page numbers right along with
        # the image it belongs to - from the top down, so nothing gets
        # overwritten mid-shift.
        for old_num in sorted((n for n in self.pages_html if n >= first_new), reverse=True):
            self.pages_html[old_num + shift] = self.pages_html.pop(old_num)

        if self.range_to is not None and self.range_to >= first_new:
            self.range_to += shift

        word = "page" if shift == 1 else "pages"
        self.announce(
            f"Pasted {shift} {word} as page {first_new}"
            + (f" to {last_new}" if shift > 1 else "")
            + f". This document now has {self.pdf.page_count} pages. Refining and starting OCR."
        )
        with wx.BusyCursor():
            self.pdf.refine_pages(list(range(first_new, last_new + 1)))
        self.start_ocr(first_new, last_new)

    def _open_initial_pdf_path(self):
        """Opens the PDF this app was launched with on the command line
        (see MainFrame.__init__ / main.py) - the same thing on_upload
        does after the file picker, just skipping the picker itself
        since Windows already told us which file via "Open with"."""
        path = self._initial_pdf_path
        self._initial_pdf_path = None
        if not path or not os.path.exists(path):
            wx.MessageBox(
                f"Could not open this file - it doesn't seem to exist:\n\n{path}",
                "Error", wx.OK | wx.ICON_ERROR,
            )
            return
        self._open_pdf_path(path)

    def _open_pdf_path(self, path):
        """Shared by on_upload (after the file picker) and
        _open_initial_pdf_path (a path handed to us on the command
        line) - everything that happens once we actually have a
        document to load, regardless of how we got it.

        `path` is either a single string (a .pdf, or one image file)
        or a list of strings (a batch of several image files opened
        together as one multi-page document - see on_upload). Which
        concrete class ends up in self.pdf (PDFDocument vs
        ImageDocument) is decided right here, once, based on that -
        every other method in this class only ever calls the small
        shared interface both classes implement (see ImageDocument's
        own docstring in pdf_processor.py), so nothing past this point
        needs to know or care which one it's actually talking to."""
        is_batch = isinstance(path, list)
        first_path = path[0] if is_batch else path
        is_image = is_batch or os.path.splitext(first_path)[1].lower() in IMAGE_EXTENSIONS

        # A PDF this app itself previously exported in OCR Format
        # carries its own embedded copy of the finished OCR'd pages
        # (see pdf_processor.try_load_aurareader_payload) - recognize
        # that here, before anything else, and load it directly rather
        # than treating it as a brand new document: no OCR, no
        # page-range screen, full original structure intact. Applies
        # to a copy received from someone else just the same, since
        # the data lives inside the file itself.
        if not is_image:
            payload = pdf_processor.try_load_aurareader_payload(first_path)
            if payload:
                self._open_aurareader_pdf_payload(first_path, payload)
                return

        try:
            if self.pdf:
                self.pdf.close()
            self.pdf = ImageDocument(path) if is_image else PDFDocument(path)
            self.pdf_path = first_path
        except Exception as ex:
            kind = "image file(s)" if is_image else "PDF"
            wx.MessageBox(f"Could not open this {kind}: {ex}", "Error", wx.OK | wx.ICON_ERROR)
            return

        self.pages_html = {}
        self.current_page = None
        self._loaded_from_saved = False
        self._reset_bookmarks()
        self._ask_conversation = []
        count = self.pdf.page_count
        doc_noun = "Image" if is_image and count == 1 else ("Images" if is_image else "PDF")

        if is_image:
            # Images have no text layer, so only the two OCR engines apply.
            # The offline dialog (only shown when there is no internet) is
            # still the way to pick between them here.
            self._maybe_prompt_offline_mode()
            self._apply_ocr_method("tesseract" if self._offline_mode else "gemini", persist=False)
            text_layer = "scanned"
        else:
            # A PDF: look at the file and pre-select a Reading method. The
            # person then confirms or changes it next to the page range.
            text_layer = self._pick_initial_ocr_method()

        mode_note = self._mode_note()

        if is_image:
            # Any image-sourced document (1 page or many) skips the
            # range-selection panel entirely and starts OCR on the
            # whole thing immediately - unlike a PDF, where a genuine
            # partial-range selection is a meaningful, common thing to
            # want (e.g. a 300-page scanned book). A batch of photos
            # someone just selected is, by its nature, already exactly
            # the set of pages they want processed; making that
            # require an extra manual Submit/Process Entire Document
            # press (and, before that, a correct From/To range) added
            # a step that was easy to get wrong - e.g. leaving To at
            # its old value after adding pages one at a time - which
            # silently OCR'd (and therefore later saved/exported) only
            # PART of the document with no obvious warning that anything
            # was missing.
            #
            # Refine Images is still applied - just automatically, on
            # every page, right before OCR runs on it - rather than
            # requiring a separate manual button press first. See
            # image_refine.py: auto_crop/deskew/auto_orient are all
            # deliberately safe no-ops on a page that doesn't need any
            # correction, so running this unconditionally costs nothing
            # on an already-clean page and only ever helps a crooked/
            # sideways/cluttered one. The manual Refine Images menu
            # item / F5 shortcut (see on_refine_images) is left in
            # place for re-running it on demand later if ever needed -
            # this just means it's no longer something the user has to
            # remember to do themselves before every OCR run.
            self.announce(f"{doc_noun} uploaded{mode_note}. It has {count} page"
                           f"{'s' if count != 1 else ''}. Refining and starting OCR.")
            self.range_panel.Hide()
            self.display_mode_label.Show()
            self.display_mode_combo.Show()
            self._hide_progress_display()
            self.web_view.Hide()
            self.Layout()
            self._force_real_foreground()
            with wx.BusyCursor():
                self.pdf.refine_pages()
            self.start_ocr(1, count)
            return

        # Every PDF - including a single page - now shows the page range
        # row, because the Reading method box lives there and choosing it
        # is the point of this step. A one-page file simply starts with
        # From 1 / To 1; Submit (or Enter) is the one extra press.
        found = {
            "typed": "This looks like a typed document.",
            "scanned": "This looks like a scanned document.",
            "mixed": "This document has both typed and scanned pages.",
        }.get(text_layer, "")
        self.announce(
            f"{doc_noun} uploaded. It has {count} page{'s' if count != 1 else ''}. {found} "
            f"Reading method is set to {self._ocr_method_label_text()}. Change it in the Reading "
            f"method box if you like, enter a page range and press Submit, or press Process "
            f"Entire Document."
        )

        self.upload_btn.Show()
        self.view_saved_btn.Show()
        self.range_panel.Show()
        self.display_mode_label.Show()
        self.display_mode_combo.Show()
        self._hide_progress_display()
        self.web_view.Hide()
        self.from_ctrl.SetValue("1")
        self.to_ctrl.SetValue(str(count))
        self.Layout()
        # _maybe_prompt_offline_mode() may have just shown the modal
        # OfflineModeDialog, which forces itself to genuine OS
        # foreground via _force_real_foreground (see
        # _ensure_foreground_for_dialog) so NVDA announces it. Once that
        # dialog closes, the OS foreground doesn't always reliably
        # return to THIS frame on its own - the same underlying Win32
        # foreground-activation restriction that made the dialog need
        # forcing in the first place can leave this frame without real
        # OS keyboard focus even though wx believes SetFocus() below
        # succeeded (see _force_real_foreground's own docstring). When
        # that happens, neither the menu's F6/F9 accelerators nor
        # on_char_hook's fallback ever see the keypress, since both
        # require the frame to genuinely hold focus, not just believe
        # it does - which is exactly why "OK"/"OCR Entire Document"
        # stopped responding to F6/F9 specifically after opening a
        # document in Offline Mode. Re-forcing foreground here (mirrors
        # _focus_webview_robustly's identical use of this same call
        # right before its own SetFocus()) is a harmless no-op on a
        # normal online open, where no such dialog was ever shown.
        self._force_real_foreground()
        self.from_ctrl.SetFocus()

    def _maybe_prompt_offline_mode(self):
        """Decides whether THIS newly-opened document should be
        processed in Offline Mode (see PDFDocument.extract_page_html_offline
        and OfflineModeDialog) and sets self._offline_mode accordingly.

        The dialog is only ever shown when this machine is
        automatically detected as currently having NO internet
        connection (see _has_internet_connection) - when a connection
        is detected, this silently proceeds in normal online mode with
        no interruption at all. If the user previously checked "Don't
        show this message again" on the dialog, their last answer is
        reused silently every time a connection is genuinely missing,
        from then on - no dialog, no interruption there either."""
        if _has_internet_connection():
            self._offline_mode = False
            return

        if config_manager.get_offline_dialog_skip():
            self._offline_mode = config_manager.get_offline_dialog_choice()
            return

        _ensure_foreground_for_dialog(self)
        dlg = OfflineModeDialog(self)
        try:
            result = dlg.ShowModal()
            self._offline_mode = (result == wx.ID_YES)
            if dlg.get_skip_next_time():
                config_manager.set_offline_dialog_skip(True)
                config_manager.set_offline_dialog_choice(self._offline_mode)
        finally:
            dlg.Destroy()

    @_guarded("closing the document")
    def close_current_document(self):
        """Ctrl+W: closes the currently open document and returns to the
        upload screen, without closing the whole app (Alt+F4 still does
        that). Mirrors the initial, nothing-loaded-yet state.

        A document counts as "open" here even after being loaded from a
        saved file (where self.pdf itself may be None - see
        _load_saved_document_entry) as long as there's OCR'd content to
        show, so the "No document is currently open" message only fires
        when there's genuinely nothing on screen."""
        if self.pdf is None and not self.pages_html:
            self.announce("No document is currently open.")
            return

        if not self._maybe_save_before_closing():
            return

        audio_announcer.stop()
        beep_player.stop()
        self._please_wait_timer.Stop()

        if self.pdf:
            try:
                self.pdf.close()
            except Exception:
                pass

        self.pdf = None
        self.pdf_path = None
        self.pages_html = {}
        self.current_page = None
        self.range_from = None
        self.range_to = None
        self._append_range_offset = 0
        self._ocr_running = False
        self._current_page_has_indicator = False
        self._combined_pages = None
        self._loaded_from_saved = False
        self._reset_bookmarks()
        self._ask_conversation = []
        # Explicitly cancel any in-flight aggressive focus-retry sequence
        # (see _focus_webview_robustly) that might otherwise still be
        # ticking from the last page you were reading. Left unchecked, a
        # stray retry firing after this point would yank focus back into
        # the webview even after upload_btn.SetFocus() below - and once
        # WebView2 has focus, it claims the Alt key for its own purposes
        # regardless of what page is loaded in it, blocking the real menu
        # bar from activating with a single tap.
        self._webview_focus_pending = False
        self._focus_attempts_left = 0

        # Reset the OS window title back to the plain app name - the
        # title is always kept generic now (see go_to_page's own
        # comment on why: F4/on_report_page_number is the one way to
        # hear the page number, not the title bar/Insert+T), so this
        # is really just resetting from whatever build_page_html's
        # embedded page content set as the browser's own document
        # title, not undoing any page-number text.
        self.SetTitle(APP_TITLE)

        self.upload_btn.Show()
        self.view_saved_btn.Show()
        self.range_panel.Hide()
        self.display_mode_label.Show()
        self.display_mode_combo.Show()
        self._hide_progress_display()
        self._show_raw_html(
            "<html><body><p>Upload a PDF to begin.</p></body></html>", ""
        )
        self.web_view.Hide()
        self.Layout()

        self.announce("Document closed. Open a new document to continue.")
        self.upload_btn.SetFocus()

    def _maybe_save_before_closing(self) -> bool:
        """Ask whether to save the current document's OCR'd content
        before closing it (or exiting the app). Returns True if the
        caller should go ahead and close/exit, False if the user backed
        out and closing should be cancelled instead.

        Shared by both close_current_document (Ctrl+W) and on_close
        (Alt+F4 / the window's own close button) - a single check here
        covers both.

        Nothing to ask if no page has actually finished OCR yet - there
        would be nothing to save. Also nothing to ask if this document
        was itself loaded from a save via View Saved Documents - it's
        already saved, unmodified (reopening a saved document doesn't
        allow further OCR - see _load_saved_document_entry), so prompting
        again here would just be repeated noise for something the user
        already explicitly saved once. Likewise nothing to ask when the
        document was processed in Offline Mode - Ctrl+W closes straight
        to the Open Document screen and Alt+F4 exits straight away, with
        no prompt either way; "Save/Export Document..." remains
        available from the File menu at any time if the user does want
        to save an offline-processed document, this only skips the
        automatic ask-on-close for it."""
        # Bookmarks that are not inside any saved file yet are the person's own
        # work too: in every mode, including Offline Mode and a reopened save
        # whose file could not be written, closing asks first.
        has_unsaved_bookmarks = bool(self._bookmarks) and self._bookmarks_unsaved
        if not self.pages_html or (self._loaded_from_saved and not has_unsaved_bookmarks):
            return True
        # Offline-processed PDFs close without asking (see above). A document
        # made from photos always asks: the photos are the person's own
        # work and cannot be reopened as a document later without redoing it.
        if self._offline_mode and not isinstance(self.pdf, ImageDocument) and not has_unsaved_bookmarks:
            return True

        default_name = saved_documents.default_save_name(self.pdf_path) if self.pdf_path else "Untitled document"

        # Same WebView2-focus workaround used before every other dialog
        # in this app (see _ensure_foreground_for_dialog's own
        # docstring) - without it, this particular dialog is the one
        # most likely to pop up right after the reading pane had
        # keyboard focus (Ctrl+W is pressed while reading), which is
        # exactly the situation this call exists to fix.
        _ensure_foreground_for_dialog(self)
        choice = wx.MessageBox(
            (f'Save "{default_name}" with your bookmarks, so they are kept?' if has_unsaved_bookmarks
             else f'Save "{default_name}" so it can be reopened quickly later?'),
            "Save document?",
            wx.YES_NO | wx.CANCEL | wx.ICON_QUESTION,
            self,
        )
        if choice == wx.CANCEL:
            return False
        if choice == wx.NO:
            return True

        ensure_save_folder_exists(self)
        maybe_prompt_for_save_folder(self)
        _ensure_foreground_for_dialog(self)
        dlg = SaveDocumentDialog(self, default_name)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                # Started to save, then backed out of naming it - don't
                # close out from under them; let them try again or
                # explicitly choose not to save.
                return False
            name = dlg.get_name() or default_name
            fmt = dlg.get_format()
        finally:
            dlg.Destroy()

        pdf_mode = "ocr"
        if fmt == "pdf" and isinstance(self.pdf, ImageDocument):
            pdf_mode = self._ask_pdf_export_mode()
            if pdf_mode is None:
                return False   # Esc on the type list: do not close, nothing saved

        return self._save_or_export(name, fmt, pdf_mode=pdf_mode)

    PDF_TYPE_KEYS = ["ocr", "original"]
    PDF_TYPE_CHOICES = [
        "OCRed PDF - clean typed text.",
        "Original PDF - cleaned scan of the real pages.",
    ]

    def _ask_pdf_export_mode(self):
        """Asks which kind of PDF to make from an image document:
        "OCRed PDF" (typed text rebuilt by OCR - see
        export_formats.to_accessible_pdf) or "Original PDF" (the real
        page pictures, cleaned up - see image_refine.prepare_original_pages
        and export_formats.to_image_pdf).

        Only asked for an image-sourced document exporting to PDF (see
        on_export_document); a PDF-sourced document always uses the OCRed
        kind. The last choice is remembered and pre-selected.

        A plain wx.SingleChoiceDialog is used deliberately: a native list
        dialog, so NVDA reads each choice with its full description and
        Up/Down/Enter/Esc just work, with no extra accessibility wiring.

        Returns "ocr", "original", or None if the person cancelled (Esc)
        - cancelling must abort the export, not silently pick one."""
        _ensure_foreground_for_dialog(self)
        dlg = wx.SingleChoiceDialog(
            self,
            "How should these images be saved as a PDF?",
            "Choose PDF Type",
            self.PDF_TYPE_CHOICES,
        )
        try:
            try:
                remembered = config_manager.get_pdf_export_type()
            except AttributeError:      # an older config_manager.py next to this gui.py
                remembered = "ocr"
            dlg.SetSelection(self.PDF_TYPE_KEYS.index(remembered))
            if dlg.ShowModal() != wx.ID_OK:
                return None
            choice = self.PDF_TYPE_KEYS[dlg.GetSelection()]
        finally:
            dlg.Destroy()
        try:
            config_manager.set_pdf_export_type(choice)
        except AttributeError:
            pass
        return choice

    def _export_original_format_pdf(self, name: str):
        """Synchronous Original PDF export, used when saving as part of
        closing the document (the document - and any temporary pasted
        images - must still exist until it finishes). Returns
        (path, reports). The Save/Export dialog uses the background
        version below instead, which reports progress as it goes. Always
        starts from each page's ORIGINAL photo, in the current page order
        (Move Page Up/Down respected)."""
        import image_refine
        import shutil
        tmp = tempfile.mkdtemp(prefix="aurareader_pdf_")
        try:
            self.announce("Preparing the Original PDF. Each page takes a few seconds. Please wait.")
            with wx.BusyCursor():
                results = image_refine.prepare_original_pages(list(self.pdf._original_paths), tmp)
                path = saved_documents.export_original_format_pdf(
                    [p for p, _ in results], name, self.pdf_path)
            return path, [r for _, r in results]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _start_original_pdf_export(self, name: str):
        """Original PDF export in the background: preparing a page takes
        several seconds, so the window must stay responsive and the person
        must hear progress. Works on a copy of the original photo list, so
        closing or reordering the document meanwhile cannot disturb it."""
        originals = list(self.pdf._original_paths)
        pdf_path = self.pdf_path
        count = len(originals)
        self.announce(
            f"Preparing {count} page{'s' if count != 1 else ''} for the Original PDF. "
            f"Each page takes a few seconds. Please wait."
        )

        def worker():
            import image_refine
            import shutil
            tmp = tempfile.mkdtemp(prefix="aurareader_pdf_")
            try:
                results = image_refine.prepare_original_pages(
                    originals, tmp,
                    progress=lambda done, total: wx.CallAfter(self._on_original_progress, done, total),
                )
                path = saved_documents.export_original_format_pdf(
                    [p for p, _ in results], name, pdf_path)
                wx.CallAfter(self._on_original_export_done, name, path, [r for _, r in results], None)
            except Exception as ex:
                wx.CallAfter(self._on_original_export_done, name, None, None, ex)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        threading.Thread(target=worker, daemon=True).start()

    def _on_original_progress(self, done: int, total: int):
        if done < total:
            self.announce(f"Page {done} of {total} prepared.", background=True)

    def _on_original_export_done(self, name: str, path, reports, error):
        """Runs on the GUI thread when the background Original PDF export
        ends. Announces a one-sentence verdict, then shows the full
        page-by-page quality report in a native message box (NVDA reads it
        in full, and it can be copied) - this report is how a blind user
        can trust the result without asking a sighted colleague."""
        import image_refine
        if error is not None:
            _ensure_foreground_for_dialog(self)
            wx.MessageBox(
                f"Could not save the Original PDF:\n\n{type(error).__name__}: {error}",
                "Save failed", wx.OK | wx.ICON_ERROR,
            )
            return
        self._show_original_report(name, path, reports)

    def _show_original_report(self, name: str, path: str, reports: list):
        """Announces the one-sentence verdict and shows the page-by-page
        quality report in a native message box. Shared by the background
        export (Save/Export dialog) and the save-before-closing path."""
        import image_refine
        headline = image_refine.summarize_reports(reports)
        self.announce(f'Saved "{name}" as an Original PDF to {path}. {headline}')
        lines = [headline, ""]
        lines += [image_refine.describe_page(i, r) for i, r in enumerate(reports, 1)]
        lines += ["", f"Saved to: {path}"]
        _ensure_foreground_for_dialog(self)
        wx.MessageBox(
            "\n".join(lines), "Original PDF saved - quality report",
            wx.OK | (wx.ICON_WARNING if any(r.get("warnings") for r in reports) else wx.ICON_INFORMATION),
        )

    def _save_or_export(self, name: str, fmt: str, pdf_mode: str = "ocr") -> bool:
        """Does the actual save/export work for whichever format was
        chosen in SaveDocumentDialog, and announces the result. Shared
        by both _maybe_save_before_closing (the automatic prompt when
        closing a document) and on_export_document (an explicit
        Save/Export at any time). Returns True on success, False if it
        failed (after already showing a friendly error).

        pdf_mode ("ocr" or "original") only matters when fmt == "pdf" -
        see _ask_pdf_export_mode for what "original" means and when
        it's actually offered; every other caller can safely leave
        this at its default."""
        try:
            if fmt == "html":
                dest = saved_documents.save_document(
                    self.pdf_path, self.range_from, self.range_to, self.pages_html, name,
                    bookmarks=self._bookmarks)
                self._bookmark_targets[dest] = "html"
                self._bookmarks_unsaved = False
                self.announce(f'Saved "{name}". It can be reopened from View Saved Documents.')
            elif fmt == "pdf" and pdf_mode == "original":
                path, reports = self._export_original_format_pdf(name)
                self._show_original_report(name, path, reports)
            else:
                path = saved_documents.export_document(
                    self.pages_html, name, fmt, self.pdf_path, bookmarks=self._bookmarks)
                if fmt == "pdf":
                    self._bookmark_targets[path] = "pdf"
                    self._bookmarks_unsaved = False
                kind = {"pdf": "PDF", "docx": "Word document"}.get(fmt, "plain text")
                self.announce(f'Exported "{name}" as {kind} to {path}.')
        except Exception as ex:
            _ensure_foreground_for_dialog(self)
            wx.MessageBox(
                f"Could not save this document:\n\n{type(ex).__name__}: {ex}",
                "Save failed", wx.OK | wx.ICON_ERROR,
            )
            return False

        return True

    @_guarded("saving the document")
    def on_export_document(self, event):
        """Save/Export Document... - available any time OCR'd content
        is on screen, not only when closing the document (unlike the
        automatic save prompt in _maybe_save_before_closing). Lets the
        user pick a name, a format (HTML/PDF/Word/Plain Text), and a
        save folder, then saves/exports immediately.

        For an image-sourced document exporting to PDF specifically,
        also asks Original Format vs OCR Format first (see
        _ask_pdf_export_mode) - every other format/document
        combination is unaffected and behaves exactly as before."""
        if not self.pages_html:
            self.announce("There's no OCR'd content to save yet.")
            return

        default_name = saved_documents.default_save_name(self.pdf_path) if self.pdf_path else "Untitled document"
        ensure_save_folder_exists(self)
        maybe_prompt_for_save_folder(self)
        _ensure_foreground_for_dialog(self)
        dlg = SaveDocumentDialog(self, default_name)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            name = dlg.get_name() or default_name
            fmt = dlg.get_format()
        finally:
            dlg.Destroy()

        pdf_mode = "ocr"
        if fmt == "pdf" and isinstance(self.pdf, ImageDocument):
            pdf_mode = self._ask_pdf_export_mode()
            if pdf_mode is None:
                return   # Esc on the choice dialog cancels the whole export
            if pdf_mode == "original":
                self._start_original_pdf_export(name)
                return

        self._save_or_export(name, fmt, pdf_mode=pdf_mode)

    def on_choose_save_folder(self, event):
        """Choose Save Folder... - lets the user set (or change) the
        folder every future save/export automatically goes into,
        without needing to open the Save/Export dialog first. See
        choose_save_folder() for the validation this performs."""
        new_path = choose_save_folder(self)
        if new_path:
            self.announce(f"OCR'd documents will now be saved to {new_path}.")

    def on_open_help(self, event):
        """F1 (and Help menu / popup menu's "User Guide" item) - opens
        help.html (see main.spec, which bundles it alongside main.exe)
        in the user's default web browser. Deliberately opened in the
        default browser rather than inside AuraReader's own reading
        pane (self.web_view) - that would either interrupt whatever
        document is currently open/mid-OCR, or require a whole separate
        state-management path to avoid doing so; the default browser is
        already a fully accessible, familiar environment the user's
        screen reader works in every day, with zero risk of disturbing
        the document they were reading.

        Verified against integrity.MANIFEST before opening (see that
        module's docstring) - refuses to open a help.html that doesn't
        match what this build actually shipped with, rather than
        silently trusting whatever's on disk under that name."""
        help_path = _bundled_resource_path("help.html")
        if not integrity.verify(help_path, "help.html"):
            self.announce(
                "The help file could not be verified and was not opened, for your safety."
            )
            return
        webbrowser.open(help_path)

    def on_whats_new(self, event):
        """Help menu / popup menu's "What's New" item - shows what changed
        in this version (see WHATS_NEW_TEXT). Opened from a menu, which
        runs after the menu closes, so no CallAfter is needed here."""
        try:
            self._force_real_foreground()
        except Exception:
            pass
        dlg = WhatsNewDialog(self)
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()

    def on_open_license(self, event):
        """Help menu / popup menu's "License Agreement" item - opens
        license.html (the same terms shown and accepted during
        installation - see AuraReader.iss's LicenseFile) in the
        default browser, for anyone who wants to re-read them later.
        Same reasoning as on_open_help for using the default browser
        rather than the app's own reading pane, and for verifying
        against integrity.MANIFEST before opening."""
        license_path = _bundled_resource_path("license.html")
        if not integrity.verify(license_path, "license.html"):
            self.announce(
                "The license file could not be verified and was not opened, for your safety."
            )
            return
        webbrowser.open(license_path)

    def on_about(self, event):
        """Help menu / popup menu's "About AuraReader" item - shows the
        application name, version, and publisher (see the APP_VERSION /
        APP_PUBLISHER constants near the top of this file), plus a
        short credits line, in a simple, fully keyboard/screen-reader
        accessible message dialog. This is the one place inside the
        running app itself where that information is actually visible
        - Windows Explorer's Properties dialog and the installer/
        uninstaller entry both already show it (see version_info.txt
        and AuraReader.iss), but neither of those is reachable from
        inside AuraReader while it's running."""
        message = (
            f"{APP_TITLE}\n"
            f"Version {APP_VERSION}\n"
            f"Publisher: {APP_PUBLISHER}\n\n"
            f"An accessible OCR-based PDF reader designed for blind and "
            f"low-vision users.\n\n"
            f"Created by Indranil Kesh with the assistance of AI. "
            f"Special thanks to Pradip Chandra Sikdar for participating "
            f"in the beta-testing programme and to Nikita Marti for "
            f"providing the software's voice-over recordings."
        )
        wx.MessageBox(message, f"About {APP_TITLE}", wx.OK | wx.ICON_INFORMATION, self)

    def on_view_saved_documents(self, event):
        """Opens the 'Saved Documents' list (File menu, popup menu, or
        the button on the upload screen). If a document is currently
        open with unsaved OCR'd content, offers to save it first (same
        prompt as closing), since opening a saved document replaces
        what's currently on screen."""
        if not self._maybe_save_before_closing():
            return

        dlg = SavedDocumentsDialog(self)
        try:
            if dlg.ShowModal() == wx.ID_OK:
                entry = dlg.get_selected_entry()
                if entry:
                    self._open_saved_document_entry(entry)
        finally:
            dlg.Destroy()

    def _open_saved_document_entry(self, entry: dict):
        """Opens a selection from View Saved Documents. An HTML save
        carries this app's own embedded data and reopens straight back
        into the reader (see _load_saved_document_entry). A PDF or
        Plain Text export carries no such data, so it's opened with
        Windows' own default application for that file type instead -
        the same as double-clicking it in File Explorer - since this
        app has no way to load OCR'd content back out of either
        format."""
        fmt = entry.get("format", "html")
        if fmt == "html":
            self._load_saved_document_entry(entry)
            return

        path = entry.get("saved_path")

        # An OCR Format PDF exported by this app carries its own
        # embedded copy of the OCR'd pages (see
        # pdf_processor.try_load_aurareader_payload) - if this one
        # does, reopen it straight back into the reader, exactly like
        # an HTML save, with every original heading/list/table intact
        # and no re-OCR. A PDF WITHOUT that attachment (an "Original
        # Format" image PDF, which by design has no OCR'd text to
        # carry, or one that's since been replaced by something else)
        # falls through to the external viewer below, as before.
        if fmt == "pdf" and path:
            payload = pdf_processor.try_load_aurareader_payload(path)
            if payload:
                self._open_aurareader_pdf_payload(path, payload)
                return

        try:
            os.startfile(path)
        except Exception as ex:
            wx.MessageBox(
                f"Could not open this file:\n\n{type(ex).__name__}: {ex}",
                "Error", wx.OK | wx.ICON_ERROR,
            )
            return

        kind = {"pdf": "PDF", "docx": "Word document"}.get(fmt, "plain text")
        name = entry.get("display_name") or "the document"
        self.announce(f'Opened "{name}" ({kind}) in its default application.')

    def _load_saved_document_entry(self, entry: dict):
        """Loads a previously saved document's OCR'd pages straight from
        disk (no PDF re-upload, no OCR calls) and displays the first
        page, same as finishing OCR for a freshly uploaded document."""
        try:
            payload = saved_documents.load_saved_document(entry.get("saved_path"))
        except Exception as ex:
            wx.MessageBox(
                f"Could not open this saved document:\n\n{type(ex).__name__}: {ex}",
                "Error", wx.OK | wx.ICON_ERROR,
            )
            return

        if self.pdf:
            try:
                self.pdf.close()
            except Exception:
                pass

        self.pdf = None
        self.pdf_path = payload.get("pdf_path")
        self.pages_html = payload.get("pages", {})
        self.range_from = payload.get("range_from")
        self.range_to = payload.get("range_to")
        self.current_page = None
        self._ocr_running = False
        self._current_page_has_indicator = False
        self._combined_pages = None
        self._loaded_from_saved = True
        self._load_bookmarks(payload, entry.get("saved_path"), "html")

        self.upload_btn.Hide()
        self.view_saved_btn.Hide()
        self.range_panel.Hide()
        self.display_mode_label.Hide()
        self.display_mode_combo.Hide()
        self._hide_progress_display()

        name = payload.get("display_name") or "the saved document"
        self.announce(f'Opened saved document "{name}", pages {self.range_from} to {self.range_to}.'
                      + self._bookmark_open_note())
        if self.range_from is not None:
            self.go_to_page(self.range_from)

    def _open_aurareader_pdf_payload(self, path: str, payload: dict):
        """Opens a PDF that was previously exported by this app in OCR
        Format - recognized by the OCR data attachment export_formats.
        _embed_pages_payload embeds inside it (see
        pdf_processor.try_load_aurareader_payload) - by loading its
        original OCR'd pages straight from that attachment instead of
        treating it as a brand new, never-before-seen PDF: no OCR (of
        any kind, online or offline), no page-range selection screen,
        and every original heading, list, table, and link comes back
        exactly as first produced, rather than being re-derived from
        the PDF's rendered appearance. Shared by every way a document
        can arrive here - Open Document/Ctrl+O/Paste on such a file
        (see _open_pdf_path) and View Saved Documents (see
        _open_saved_document_entry) - and works the same whether this
        copy of the file was exported on this computer or on a
        completely different one it was sent to, since the data
        travels inside the file itself.

        Same post-load state as _load_saved_document_entry (self.pdf
        stays None - there's no source PDF/image to OCR or render any
        further pages from, just the already-finished pages_html - and
        _loaded_from_saved is set so closing doesn't pointlessly offer
        to save content that's already a saved file)."""
        if self.pdf:
            try:
                self.pdf.close()
            except Exception:
                pass

        try:
            pages = {int(k): v for k, v in payload.get("pages", {}).items()}
        except (TypeError, ValueError) as ex:
            wx.MessageBox(
                f"Could not read this PDF's embedded OCR data:\n\n{type(ex).__name__}: {ex}",
                "Error", wx.OK | wx.ICON_ERROR,
            )
            return

        self.pdf = None
        self.pdf_path = path
        self.pages_html = pages
        self.range_from = min(pages) if pages else None
        self.range_to = max(pages) if pages else None
        self.current_page = None
        self._ocr_running = False
        self._current_page_has_indicator = False
        self._combined_pages = None
        self._loaded_from_saved = True
        self._append_range_offset = 0
        self._ask_conversation = []
        self._load_bookmarks(payload, path, "pdf")

        self.upload_btn.Hide()
        self.view_saved_btn.Hide()
        self.range_panel.Hide()
        self.display_mode_label.Hide()
        self.display_mode_combo.Hide()
        self._hide_progress_display()

        title = payload.get("title") or os.path.splitext(os.path.basename(path))[0] or "the document"
        self.announce(
            f'Opened "{title}", pages {self.range_from} to {self.range_to}. '
            "Already processed - no OCR needed." + self._bookmark_open_note()
        )
        if self.range_from is not None:
            self.go_to_page(self.range_from)

    # --------------------------------------------------------- range/ocr

    def on_ok_range(self, event):
        """"Select Page Range..." (menu item) / "Submit" (the button on
        range_panel itself - see self.ok_btn). Two different things
        happen here depending on whether range_panel is currently
        visible:

        - Panel already visible (the normal case right after opening a
          document, before any OCR has run yet) - reads From/To and
          submits, exactly as always.
        - Panel currently HIDDEN (meaning OCR already ran for an
          earlier range, and the reading view is what's on screen now)
          - this is the "I want to keep reading further" scenario: re-
          reveals the panel, pre-filled with a sensible continuation
          range (starting right after the last page already OCR'd),
          rather than silently submitting whatever stale values happen
          to still be sitting in From/To from the very first selection.
          The user reviews/adjusts the range and activates this SAME
          control again (now that the panel is visible) to actually
          submit it - see start_ocr's continuation handling for what
          happens next."""
        if not self.pdf:
            self.announce("Please open a document first.")
            return

        if not self.range_panel.IsShown():
            count = self.pdf.page_count
            next_from = (self.range_to or 0) + 1
            if next_from > count:
                self.announce("The entire document has already been processed.")
                return
            self.from_ctrl.SetValue(str(next_from))
            self.to_ctrl.SetValue(str(count))
            self.range_panel.Show()
            self.Layout()
            self.from_ctrl.SetFocus()
            self.announce(
                f"Select a page range to continue OCR, starting from page {next_from}."
            )
            return

        try:
            frm = int(self.from_ctrl.GetValue().strip())
            to = int(self.to_ctrl.GetValue().strip())
        except ValueError:
            self.announce("Please enter valid page numbers in From and To.")
            return

        # See _append_pdf_pages: when a newly-added PDF's own page
        # range is what's actually showing here (offset != 0), From/To
        # are in THAT pdf's own local numbering, not this document's
        # absolute page numbers - validate against its own page count
        # and translate frm/to by the offset before they're used for
        # anything else. offset is 0 (a no-op translation) for every
        # other, ordinary use of this panel.
        offset = self._append_range_offset
        self._append_range_offset = 0
        local_count = self.pdf.page_count - offset
        if frm < 1 or to > local_count or frm > to:
            self.announce(f"Invalid range. This document has {local_count} pages.")
            return
        frm += offset
        to += offset

        self.range_panel.Hide()
        self.Layout()
        if self.current_page is not None:
            # Continuing after already reading part of the document -
            # return focus to the reading pane rather than leaving it
            # wherever it lands after the panel disappears. The
            # first-run case doesn't need this - go_to_page (called
            # from inside _on_page_ready once the first page arrives)
            # already manages focus for that case.
            self.web_view.SetFocus()
        self.start_ocr(frm, to)

    def on_report_page_number(self, event):
        """F4 - a real AuraReader shortcut that speaks the current page
        number directly, added as an alternative to relying on NVDA's
        own native Insert+T "report title bar" command. Insert+T isn't
        something this app defines or can rebind - NVDA reads whatever
        window title is currently focused on its own, entirely outside
        this app's control - and Insert+<key> combinations in general
        are claimed by NVDA itself as its default modifier before they
        ever reach this app, so a shortcut on a plain function key
        (matching F1/F5/F6/F7/F8/F9 elsewhere in this app) is used
        instead of attempting another Insert combination.

        Says the same thing the title bar already shows (see
        go_to_page's own SetTitle call) - this doesn't add any new
        information, just a second, guaranteed-reachable way to hear
        it on demand."""
        if self.current_page is None:
            self.announce("No document page is currently open.")
            return
        self.announce(f"Page {self.current_page} of {self.range_to}.")

    def on_refine_images(self, event):
        """"Refine Images" (F5) - re-crops, straightens, and corrects
        the orientation of EVERY page of the currently open
        image-sourced document, THEN re-OCRs the whole thing with the
        refined result - a genuinely repeatable "redo this" action,
        available at any time, not just right after opening.

        Refining now also happens automatically the moment images are
        opened or added (see _open_pdf_path / _append_image_pages), so
        by the time OCR has actually run there's normally nothing left
        in the "not yet refined" sense - an earlier version of this
        method only ever targeted not-yet-processed pages for exactly
        that reason, which meant pressing F5 after OCR had already
        finished always just reported nothing left to do, even though
        the whole point of pressing it was to ask for a redo (e.g. the
        automatic auto-orient step guessed wrong, or Tesseract wasn't
        available yet on first import but is now). This version always
        forces every page through refine_pages again - always
        re-derived from that page's ORIGINAL file, never from an
        already-refined copy, so redoing it repeatedly never
        compounds - and then re-OCRs every page, overwriting whatever
        OCR result was there before.

        Only meaningful for an image-sourced document - a PDF page has
        no such notion, since it's already a precise, born-digital
        rendering rather than a photograph that could be crooked or
        sideways - so pressing this while a PDF is open just explains
        that rather than doing anything."""
        if not isinstance(self.pdf, ImageDocument):
            self.announce("Refine Images only applies to image files, not a PDF.")
            return

        count = self.pdf.page_count
        if not count:
            self.announce("There are no image pages to refine.")
            return

        self.announce("Refining images. Please wait.")
        with wx.BusyCursor():
            refined = self.pdf.refine_pages(list(range(1, count + 1)), force=True)

        word = "page" if count == 1 else "pages"
        self.announce(f"Refined {len(refined)} of {count} {word}. Starting OCR.")

        # Chain straight into re-OCR-ing the whole document with the
        # freshly refined result - same panel-hiding/focus handling
        # on_ok_range itself does right before calling start_ocr.
        # start_ocr's own continuation path (self.current_page already
        # set, if OCR ran before) simply re-runs OCR for this range and
        # overwrites the existing self.pages_html entries as each page
        # comes back, without disturbing whatever's currently on screen
        # until it's actually replaced.
        if self.range_panel.IsShown():
            self.range_panel.Hide()
            self.Layout()
            if self.current_page is not None:
                self.web_view.SetFocus()
        self.start_ocr(1, count)

    def on_ocr_entire(self, event):
        """"OCR Entire Document" - OCRs the whole document on the very
        first run. If some OCR has already happened for this document
        (range_to is already set), OCRs only what's LEFT instead -
        from the page right after the last one already processed,
        through to the end - the "just finish the rest of it" shortcut
        matching "Select Page Range..." above's continuation behavior,
        without needing to type an exact range by hand first."""
        if not self.pdf:
            self.announce("Please open a document first.")
            return

        count = self.pdf.page_count
        if self.range_panel.IsShown():
            self.range_panel.Hide()
            self.Layout()
            self._append_range_offset = 0
            if self.current_page is not None:
                self.web_view.SetFocus()
        if self.range_to:
            next_from = self.range_to + 1
            if next_from > count:
                self.announce("The entire document has already been processed.")
                return
            self.start_ocr(next_from, count)
        else:
            self.start_ocr(1, count)

    def start_ocr(self, frm: int, to: int):
        api_key = None
        model_name = None
        if self._ocr_method == "native" and not isinstance(self.pdf, PDFDocument):
            # Only a PDF has text to read directly; fall back to the
            # person's usual OCR engine rather than showing empty pages.
            self._apply_ocr_method(config_manager.get_ocr_method(), persist=False)
        if not self._offline_mode:
            api_key = config_manager.get_api_key()
            if not api_key:
                wx.MessageBox(
                    "No Gemini API key is set. Please add one first.",
                    "API key required", wx.OK | wx.ICON_WARNING,
                )
                self.prompt_for_api_key()
                api_key = config_manager.get_api_key()
                if not api_key:
                    return
            model_name = config_manager.get_model_name()

        if self.current_page is not None:
            # CONTINUATION: the user is already reading an earlier page
            # (this document has been OCR'd at least once before) and
            # is now asking for more of it - via "Select Page Range..."
            # or "OCR Entire Document" (see on_ok_range / on_ocr_entire)
            # after range_panel was re-revealed. This is deliberately a
            # much lighter-touch path than the first-run one below:
            #
            # - Extends range_from/range_to instead of resetting them,
            #   and does NOT touch self.pages_html or self.current_page
            #   - whatever's already been OCR'd, and whatever page the
            #   user is currently reading, both stay exactly as they
            #   are. Losing already-OCR'd pages or yanking the user
            #   away from what they're reading would defeat the entire
            #   point of "just get me the rest of the document."
            # - Does NOT touch self.web_view at all (no waiting-page
            #   placeholder) and does NOT play the "OCR in Progress" /
            #   "Please wait" audio or NVDA announcement sequence -
            #   _on_page_ready already routes pages that arrive while
            #   self.current_page is set into its own quiet,
            #   background-only branch (a plain status-text update, no
            #   page jump, no spoken interruption - see that method),
            #   so a SECOND loud "please wait" experience on top of
            #   that would just be noisy and redundant.
            # - Starts the OCR thread directly, immediately - no need
            #   for the on_webview_loaded-deferred dance the first-run
            #   path below uses that solely exists to let NVDA finish
            #   announcing the waiting-page text before OCR results can
            #   replace it; nothing here is being displayed for NVDA to
            #   read in the first place.
            self.range_from = min(self.range_from, frm) if self.range_from else frm
            self.range_to = max(self.range_to, to) if self.range_to else to
            self._ocr_running = True
            self.announce(f"OCRing pages {frm} to {to}.")
            self._start_ocr_thread(frm, to, api_key, model_name)
            return

        self.range_from = frm
        self.range_to = to
        self.pages_html = {}
        self.current_page = None
        self._ocr_running = True
        self._current_page_has_indicator = False
        self._combined_pages = None

        if self._ocr_method == "native":
            # No OCR, so no "OCR in Progress" audio or percentages - but
            # the reading pane still gets a short neutral page FIRST, and
            # extraction only starts once that page has finished loading
            # (see on_webview_loaded / _pending_ocr_args). Skipping this
            # step made the typed document the very first thing NVDA ever
            # met in the embedded browser, and its heading was then read
            # one word per line. The normal OCR path never had that
            # problem because its waiting page always loads first, giving
            # NVDA a moment to attach to the browser before real content
            # arrives (see the long comments below).
            self.announce("Opening without OCR. Please wait.")
            self._first_page_held = False
            self._native_ocr_fallback_pages = []
            self._webview_focus_pending = True
            self.web_view.Show()
            self.Layout()
            self._show_raw_html(
                '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
                '<title>AuraReader</title><meta name="color-scheme" content="light only">'
                '</head><body><p>Opening document without OCR. Please wait.</p></body></html>',
                "",
            )
            self._pending_ocr_args = (frm, to, None, None)
            return

        mode_note = self._mode_note()
        display_mode = config_manager.get_display_mode()

        if display_mode == "beep":
            # Beep Mode (the default since 1.2): a soft beep repeats until
            # the first page appears (stopped in go_to_page, like the audio
            # clips below). NVDA is deliberately silent here so nothing
            # talks over the beeps; F7 still speaks the percentage on demand.
            beep_player.start()
        elif display_mode == "voice":
            # Voice Mode: the recorded audio clips are the PRIMARY
            # spoken feedback for this waiting period - "OCR in
            # Progress" once, then "Please wait" replayed every 3
            # seconds, until the first page actually appears (stopped
            # in go_to_page - see audio_announcer.play_once_then_repeat's
            # own docstring for why this needs a background thread
            # rather than immediate calls). A silent no-op if either
            # clip hasn't been recorded/placed yet, or on non-Windows.
            #
            # NVDA is ALSO given a short, separate announcement here -
            # just the bare percentage ("0 percent"), never the "OCR in
            # Progress" / "Please wait" phrases themselves, so it never
            # duplicates what the recorded clips already say. This is
            # deliberately spoken through the same self.announce()
            # mechanism Text Mode uses (a real, direct NVDA
            # announcement) rather than left to whatever NVDA happens
            # to read on its own when focus lands in the WebView pane
            # (see _build_waiting_page_html's voice-mode content) -
            # that auto-read behaviour turned out to be unreliable in
            # practice, sometimes announcing nothing at all.
            self.announce(f"{self._ocr_progress_percent()} percent.")
            audio_announcer.play_once_then_repeat("ocr_in_progress", "please_wait")
        else:
            # Text Mode: no recorded audio at all - NVDA speech is the
            # only feedback, and mirrors the SAME two-part pattern the
            # audio clips use in Voice Mode: "OCR in Progress, N
            # percent" spoken once now, then "Please wait" repeated via
            # _please_wait_timer (started below) every 3 seconds until
            # the first page appears (stopped in go_to_page).
            self.announce(f"OCR in Progress{mode_note}, {self._ocr_progress_percent()} percent.")
            self._please_wait_timer.Start(3000)

        self._set_progress_display(
            f"OCR in Progress{mode_note}, {self._ocr_progress_percent()}%",
            self._ocr_progress_percent(),
        )

        # Put the message directly in the reading area (not just spoken/
        # status bar), so NVDA announces it the same natural way it
        # announces any other page content, and so it's visible to
        # low-vision users too. It gets automatically replaced the moment
        # the first page is ready, via the normal go_to_page() call in
        # _on_page_ready - no extra cleanup needed here.
        #
        # Focus is requested the same way go_to_page() does it (via the
        # _webview_focus_pending flag, picked up by on_webview_loaded once
        # THIS load actually finishes) rather than an immediate
        # SetFocus() call, which would race with WebView2's asynchronous
        # page load - see the long comment in go_to_page() for why that
        # matters, especially in the built .exe.
        self._webview_focus_pending = True
        self.web_view.Show()
        self.Layout()
        self._show_raw_html(self._build_waiting_page_html(mode_note), "")

        # Don't start the background OCR thread yet - wait until the
        # "OCR in Progress" page we just asked WebView2 to show has
        # actually finished loading (see on_webview_loaded). Starting it
        # immediately here races against WebView2's own asynchronous
        # page load: for a very small/fast document (e.g. 2-3 pages that
        # fit in a single OCR batch), the OCR response can come back -
        # and try to display the real first page - before WebView2 has
        # even rendered this loading screen. WebView2 then simply
        # cancels that still-in-flight navigation and jumps straight to
        # the real page, so the loading message is never actually seen
        # or announced and it looks like the app jumped straight from
        # the Open Document screen to the first OCR'd page. Deferring
        # the thread start until we KNOW the loading screen is genuinely
        # on screen removes that race entirely.
        self._pending_ocr_args = (frm, to, api_key, model_name)

    def _ocr_worker(self, frm: int, to: int, api_key: str, model_name: str):
        """Runs in a background thread.

        In Offline Mode (self._offline_mode), no network call is made
        at all. For each page, the PDF's own text layer is tried first
        (PDFDocument.extract_page_html_offline) - if that comes back
        empty (a scanned/handwritten page with no text layer of its
        own), a LOCAL OCR engine running on this machine is tried next
        (PDFDocument.extract_page_html_local_ocr), so scanned pages can
        still be read without the internet, as long as Tesseract OCR
        is installed locally (see pdf_processor.is_local_ocr_available).
        api_key/model_name are simply unused in Offline Mode (start_ocr
        passes None for both).

        Otherwise (normal online mode), pages are processed in small
        batches - one Gemini API call per batch, to save free-tier
        daily quota - and each page's result is pushed back to the GUI
        thread as soon as its batch is ready, never waiting for the
        whole document."""
        # Read ONCE, so changing the combo box while this run is going
        # cannot switch engines halfway through the range.
        method = self._ocr_method

        if method == "native":
            # Open without OCR: build each page straight from the PDF's own
            # text (PDFDocument.extract_page_html_offline) - no engine, no
            # network. If a page has nothing usable (scanned, or text stored
            # in a scrambled order), say so plainly instead of showing a
            # silently empty page.
            for page_num in range(frm, to + 1):
                try:
                    fragment = self.pdf.extract_page_html_offline(page_num)
                    if not fragment.strip():
                        # Say WHY there is nothing to read - a cover picture,
                        # a blank page and scrambled text each need a
                        # different explanation (and only the last is a fault).
                        kind = self.pdf.native_page_kind(page_num)
                        if kind == "blank":
                            fragment = "<p>(This page is blank.)</p>"
                        elif kind == "scrambled":
                            # The built-in text is damaged (e.g. an ePub-to-PDF
                            # conversion that stored Bengali conjuncts as stray
                            # symbols). Reading it aloud would give wrong words, so
                            # this page is read with LOCAL OCR instead - nothing
                            # leaves the computer - in the language of the page's own
                            # script, and counted so the summary can say so.
                            fragment = None
                            if pdf_processor.local_ocr_status() == "ok":
                                lang = (self.pdf.native_text_language(page_num)
                                        or config_manager.get_ocr_language())
                                try:
                                    fragment = self.pdf.extract_page_html_local_ocr(page_num, lang=lang)
                                    self._native_ocr_fallback_pages.append(page_num)
                                except Exception:
                                    fragment = None
                            if not fragment:
                                fragment = (
                                    "<p>(The built-in text on this page looks scrambled, so it cannot "
                                    "be read reliably without OCR.)</p>"
                                )
                        else:
                            fragment = (
                                "<p>(This page is only a picture, like a book cover, so there is no "
                                "text here to read.)</p>"
                            )
                except Exception as ex:
                    fragment = f"<p>Could not read this page: {ex}</p>"
                try:
                    links = self.pdf.get_links(page_num)
                except Exception:
                    links = []
                wx.CallAfter(self._on_page_ready, page_num,
                             build_page_html(page_num, to, fragment, links), frm, to)
            return

        if method == "tesseract":
            # OCR with Tesseract: always reads the rendered page image, never
            # the embedded text layer - choosing this engine means "OCR it".
            # (Use Open without OCR to read a typed PDF's own text.)
            for page_num in range(frm, to + 1):
                try:
                    status = pdf_processor.local_ocr_status()
                    if status == "ok":
                        ocr_lang = config_manager.get_ocr_language()
                        fragment = self.pdf.extract_page_html_local_ocr(page_num, lang=ocr_lang)
                    elif status == "package_missing":
                        fragment = (
                            "<p>[Local OCR isn't available yet - the pytesseract/Pillow Python "
                            "packages aren't installed (separate from Tesseract OCR itself). Run "
                            "\"pip install -r requirements.txt\" and restart the app, or rebuild "
                            "the .exe, to read this page with Tesseract.]</p>"
                        )
                    else:  # "binary_missing"
                        fragment = (
                            "<p>[Local OCR isn't available - the Tesseract OCR program couldn't "
                            "be found or run on this computer. Install it from "
                            "https://github.com/UB-Mannheim/tesseract/wiki, or set its location "
                            "in this app's Tesseract Path setting if it's already installed "
                            "somewhere non-standard, then try again.]</p>"
                        )
                except Exception as ex:
                    fragment = f"<p>Could not read this page with Tesseract: {ex}</p>"
                try:
                    links = self.pdf.get_links(page_num)
                except Exception:
                    links = []
                wx.CallAfter(self._on_page_ready, page_num,
                             build_page_html(page_num, to, fragment, links), frm, to)
            return

        # OCR with Gemini: every requested page goes to Gemini, in small
        # batches (one API call per batch, to save free-tier daily quota).
        # An earlier version silently skipped Gemini for pages that had a
        # text layer; that decision now belongs to the person, via the
        # Reading method box (Open without OCR).
        batch_size = config_manager.get_batch_size()
        needs_real_ocr = list(range(frm, to + 1))

        for i in range(0, len(needs_real_ocr), batch_size):
            chunk = needs_real_ocr[i:i + batch_size]

            images = []
            for page_num in chunk:
                try:
                    images.append((page_num, self.pdf.render_page_png(page_num)))
                except Exception as ex:
                    # Same reasoning as build_page_html's own docstring
                    # on why "Page N" is never baked into stored page
                    # content - this error page's text is stored into
                    # self.pages_html exactly like a normal page's, so
                    # it needs to stay just as reorder-safe.
                    err_html = f"<html><body><p>Could not render this page: {ex}</p></body></html>"
                    wx.CallAfter(self._on_page_ready, page_num, err_html, frm, to)

            if not images:
                continue

            try:
                fragments = ocr_batch_to_html(images, api_key, model_name)
            except Exception as ex:
                fragments = {p: f"<p>OCR failed for this page: {ex}</p>" for p, _ in images}

            for page_num, _ in images:
                fragment = fragments.get(page_num, "<p>OCR failed for this page.</p>")
                try:
                    links = self.pdf.get_links(page_num)
                except Exception:
                    links = []
                full_html = build_page_html(page_num, to, fragment, links)
                wx.CallAfter(self._on_page_ready, page_num, full_html, frm, to)

    _NATIVE_HOLD_MS = 2000

    def _show_first_page(self, page_num: int):
        """Display the first page of the requested range, announce it,
        and clear the upload/range/progress-report controls off the
        screen so only the reading view remains (they come back via
        File > Open Document / File > Progress Report, or Ctrl+O)."""
        self._first_page_held = False
        self.go_to_page(page_num)
        self.upload_btn.Hide()
        self.view_saved_btn.Hide()
        self.range_panel.Hide()
        self.display_mode_label.Hide()
        self.display_mode_combo.Hide()
        self.Layout()

    def _release_first_page_hold(self, frm: int):
        """Timer for the Open-without-OCR hold in _on_page_ready: shows
        the first page if it is still waiting for the rest."""
        if self._first_page_held and self.current_page is None and frm in self.pages_html:
            self._show_first_page(frm)

    def _on_page_ready(self, page_num: int, html: str, frm: int, to: int):
        self.pages_html[page_num] = html
        status_text = (
            f"Page {page_num} of {to} ready (range {frm}-{to}) — "
            f"{self._ocr_progress_percent()}% complete."
        )
        if self.current_page is None:
            # Still waiting for the first page of the range to appear -
            # this is the only period the "Progress Report" combo box's
            # voice/text choice applies to (see _set_progress_display).
            self._set_progress_display(status_text, self._ocr_progress_percent())
            if config_manager.get_display_mode() == "voice" and self._ocr_method != "native":
                # Same bare-percentage-only announcement as start_ocr's
                # voice branch - keeps NVDA giving live updates as pages
                # complete, without ever repeating "OCR in Progress" or
                # "Please wait" (those stay exclusive to the recorded
                # audio clips in this mode).
                self.announce(f"{self._ocr_progress_percent()} percent.", background=True)
        else:
            # The first page is already on screen and OCR is continuing
            # in the background for the rest of the range - always
            # plain text here regardless of Progress Report mode, same as
            # before this feature existed.
            self.progress_label.SetLabel(status_text)
            self.progress_label.Show()
            self.Layout()

        if page_num == frm and self.current_page is None:
            if self._ocr_method == "native" and page_num != to:
                # Open without OCR: every page is normally ready within
                # milliseconds. Showing page 1 immediately and then
                # injecting the other pages into the live document right
                # after it loads rewrites the page while NVDA is still
                # building its view of it - heard as the heading being
                # read one word per line on some loads and as two lines on
                # others. So hold the first page briefly and load the
                # WHOLE document once. A very long document still opens
                # after _NATIVE_HOLD_MS and fills in behind, as before.
                self._first_page_held = True
                wx.CallLater(self._NATIVE_HOLD_MS, self._release_first_page_hold, frm)
            else:
                self._show_first_page(page_num)

        if self._first_page_held and page_num == to and self.current_page is None:
            self._show_first_page(frm)
        # Background pages completing after the first page is already on
        # screen are deliberately NOT announced via NVDA - previously
        # this spoke "Page N is ready" for every batch, which meant a
        # steady stream of interruptions while reading. The visual
        # status text above (progress_label) and the on-page indicator
        # (see _refresh_current_page_indicator_if_needed) still update
        # silently, and "OCR complete for the selected range" below
        # still announces when the whole range finishes - only the
        # per-page chatter in between is gone.

        self._insert_page_into_document(page_num)

        if page_num == to:
            self._ocr_running = False
            if self._ocr_method == "native":
                # No OCR happened, so do not say it did. A clear line replaces
                # the bare "100%" a sighted person would otherwise be left with.
                count = to - frm + 1
                fallback = len(self._native_ocr_fallback_pages)
                label = f"Opened without OCR - {count} page{'s' if count != 1 else ''} ready."
                spoken = "Document opened without OCR."
                if fallback:
                    note = (f"{fallback} page{'s' if fallback != 1 else ''} had damaged built-in text "
                            f"and {'were' if fallback != 1 else 'was'} read with OCR instead.")
                    hint = self._fast_model_hint()
                    if hint:
                        note += " " + hint
                    label += " " + note
                    spoken += " " + note
                self.progress_label.SetLabel(label)
                self.progress_label.Show()
                self.Layout()
                self.announce(spoken, background=True)
            else:
                done = "OCR complete for the selected range."
                wx.CallLater(1000, self._refresh_current_page_indicator_if_needed)
                if self._ocr_method == "tesseract":
                    hint = self._fast_model_hint()
                    if hint:
                        done += " " + hint
                self.announce(done, background=True)

        # Live-updates the indicator on whatever page you're currently
        # reading, without requiring you to navigate away and back - see
        # _refresh_current_page_indicator_if_needed's own docstring.
        #
        # If a navigation triggered just above (go_to_page, for the very
        # first page of the range) hasn't actually finished loading yet
        # (_webview_focus_pending is still True), calling SetPage again
        # right now would cancel that still-in-flight load before it's
        # ever shown - the same race described in start_ocr, but for the
        # indicator instead of the "please wait" screen. That happens in
        # practice whenever a whole batch (e.g. a 2-3 page document that
        # fits in one OCR call) finishes so fast that this page-ready
        # callback for a later page in the batch runs before WebView2 has
        # finished loading the page displayed for the first page-ready
        # callback. In that case, skip refreshing now and let
        # on_webview_loaded retry once that navigation genuinely
        # completes.
        if not self._webview_focus_pending:
            self._refresh_current_page_indicator_if_needed()

    # -------------------------------------------------------- navigation

    def go_to_page(self, page_num):
        if page_num is None:
            return
        if page_num < self.range_from or page_num > self.range_to:
            self.announce("That page is outside the processed range.")
            return

        html = self.pages_html.get(page_num)
        if html is None:
            if self._ocr_running:
                self.announce(f"Page {page_num} is still being processed. Please wait.")
            else:
                # OCR for the requested range has already finished (or
                # this exact page was never actually included in any
                # range that was run) - telling the user to "please
                # wait" here would be a dead end, since nothing is
                # actually running to eventually produce this page.
                # Pre-fill Select Page Range with just this one page
                # and point at the existing Submit/F6 flow, so there's
                # always a concrete, one-keypress way to recover
                # instead of getting stuck.
                self.announce(
                    f"Page {page_num} was not processed. Press F6 to OCR just this page now."
                )
                if hasattr(self, "from_ctrl") and hasattr(self, "to_ctrl"):
                    self.from_ctrl.SetValue(str(page_num))
                    self.to_ctrl.SetValue(str(page_num))
                    self.range_panel.Show()
                    self.Layout()
            return

        # A real page is genuinely about to be shown - stop the "please
        # wait" audio loop from start_ocr (if it was ever started; a
        # harmless no-op otherwise, including for every ordinary page
        # navigation after the first, where nothing is playing anyway).
        audio_announcer.stop()
        beep_player.stop()
        self._please_wait_timer.Stop()

        self.current_page = page_num
        self._display_combined_document(page_num)
        # The window title is deliberately kept generic (just
        # APP_TITLE) rather than including the page number - NVDA's
        # Insert+T "report title bar" command would otherwise announce
        # whatever page number happened to be in the title, and F4/
        # on_report_page_number is meant to be the one, single way to
        # hear that (see build_page_html's own docstring for the full
        # reasoning). self.current_page/self.range_to remain the real
        # source of truth either way - read fresh every time F4 is
        # pressed, so it's always correct even right after Move Up/
        # Move Down reorders which page number this content is sitting
        # at (see _move_current_page).
        self.SetTitle(APP_TITLE)
        self.announce(f"Showing page {page_num} of {self.range_to}.")
        # NOTE: focus is deliberately NOT set here. SetPage() starts an
        # ASYNCHRONOUS load - calling SetFocus() immediately after it is a
        # race: on a fast dev machine the load usually wins, but in a
        # PyInstaller-built exe (slower WebView2 startup/navigation) the
        # focus call can fire before the control is actually ready to take
        # it, so focus silently stays wherever it was. That's why Ctrl+Page
        # Up/Down only worked after first pressing Tab - Tab forced a fresh
        # focus change once the control had finally caught up. Instead, we
        # request focus from on_webview_loaded(), which fires only once
        # this specific page has actually finished loading.

    def _ocr_progress_percent(self):
        """Percentage of the SELECTED RANGE that's been OCR'd so far.
        Genuinely live on the ongoing "OCR in Progress" indicator, since
        that now refreshes automatically as batches complete (see
        _refresh_current_page_indicator_if_needed). On the very first
        "please wait" screen (start_ocr) it can only ever read 0%: page 1
        finishing is exactly what ends that screen, so there's no moment
        where it's still showing AND progress is above 0%."""
        if self.range_from is None or self.range_to is None:
            return 0
        total = self.range_to - self.range_from + 1
        if total <= 0:
            return 0
        done = len(self.pages_html)
        return min(100, int(done / total * 100))

    def _indicator_text(self) -> str:
        """Text of the "OCR in Progress" line at the END of the reading
        document - non-empty only while OCR is still working and at
        least one page is already showing."""
        if not self._ocr_running or not self.pages_html:
            return ""
        return f"OCR in Progress — {self._ocr_progress_percent()}% complete"

    def _refresh_current_page_indicator_if_needed(self):
        """Keeps that closing "OCR in Progress" line current, in place:
        a short script rewrites just that one element, so nothing
        reloads and the reader's cursor never moves (the old
        page-by-page design had to reload the page to change it)."""
        if self._combined_pages is None or self._webview_focus_pending:
            return
        try:
            self._run_script(f"arSetIndicator({json.dumps(self._indicator_text())});")
        except Exception:
            pass

    def _show_raw_html(self, html: str, base_url: str = ""):
        """Display something other than the continuous reading document
        (a waiting page, the empty-state placeholder...) - and note that
        the document is no longer what's on screen, so the next page
        request rebuilds it instead of trying to move a cursor inside
        something that isn't there."""
        self._combined_pages = None
        self.web_view.SetPage(html, base_url)

    def _build_continuous_html(self, target_page):
        """The whole reading document: every page processed so far, in
        order, each in its own <section aria-label="Page N">, followed
        by the progress line. Returns (html, pages_included).

        Why one document instead of one page at a time: NVDA's browse
        mode keeps Up/Down Arrow entirely to itself - a page can never
        see that key, nor tell when the cursor has run off its end - so
        no scheme of "detect Down on the last line and swap in the next
        page" can work reliably. In one continuous document NVDA does it
        natively: Down from a page's last line lands on the next page's
        first line, Up from a page's first line lands on the previous
        page's last. The section label makes NVDA announce "Page N" as
        the cursor enters it; nothing is printed on the page itself, and
        stored pages are untouched so saves/exports are unaffected.

        <head>, styling and the key-handling script are taken from a
        stored page (identical for every page) so none of that is
        duplicated or changed."""
        all_pages = sorted(p for p, h in self.pages_html.items() if h)
        base = self.pages_html.get(target_page, "")
        if "<body>" not in base or "<script" not in base:
            base = next((self.pages_html[p] for p in pages
                         if "<body>" in self.pages_html[p] and "<script" in self.pages_html[p]), "")
        if not base:
            self._windowed = False
            return self.pages_html.get(target_page, ""), {target_page}

        fragments = {n: _page_body_fragment(self.pages_html[n]) for n in all_pages}
        sizes = {n: len(f.encode("utf-8")) for n, f in fragments.items()}
        pages = _choose_view_window(all_pages, sizes, target_page)
        self._windowed = len(pages) < len(all_pages)
        if self._windowed or sum(sizes[n] for n in pages) > 400_000:
            _log_note("display", f"reading document: {len(pages)} of {len(all_pages)} pages loaded "
                                 f"({sum(sizes[n] for n in pages) // 1024} KB of text), starting at page {target_page}")
        sections = "\n".join(
            f'<section id="ar-page-{n}" data-ar-page="{n}" aria-label="Page {n}" tabindex="-1">\n'
            f'{fragments[n]}\n</section>'
            for n in pages
        )
        indicator_text = self._indicator_text()
        indicator = (f'<p id="ar-ocr-indicator"{"" if indicator_text else " hidden"}>'
                     f'<strong>{html_lib.escape(indicator_text)}</strong></p>')
        script = _CONTINUOUS_SCRIPT.replace("__TARGET__", str(int(target_page)))

        body_start = base.index("<body>") + len("<body>")
        script_start = base.index("<script", body_start)
        return (base[:body_start] + "\n" + sections + "\n" + indicator + "\n" + script + "\n"
                + base[script_start:]), set(pages)

    def _display_combined_document(self, target_page):
        """Shows target_page. If the continuous document is already on
        screen and contains it, only the cursor moves (no reload, so
        nothing else about the reader's position is disturbed);
        otherwise the document is (re)built with the cursor landing on
        target_page."""
        if self._combined_pages is not None and target_page in self._combined_pages:
            self.web_view.Show()
            self.Layout()
            self._run_script(f"window.__arPin = null; arGoto({int(target_page)});")
            wx.CallLater(60, self._focus_after_goto)
            if self._pending_find_term:
                term, self._pending_find_term = self._pending_find_term, None
                wx.CallLater(150, self._run_find_in_current_page, term)
            return
        html, included = self._build_continuous_html(target_page)
        self._webview_focus_pending = True
        self.web_view.Show()
        self.Layout()
        self._load_document_html(html)
        self._combined_pages = included

    def _load_document_html(self, html: str):
        """Shows the reading document. Normal sizes go straight in; anything
        too big for SetPage is written to a temporary file and opened from
        there (and the previous such file is removed)."""
        if len(html.encode("utf-8")) <= _VIEW_DIRECT_LOAD_BYTES:
            self._view_file_url = None
            self.web_view.SetPage(html, "")
            return
        folder = os.path.join(tempfile.gettempdir(), "AuraReader-view")
        os.makedirs(folder, exist_ok=True)
        self._remove_view_files()
        path = os.path.join(folder, f"view-{uuid.uuid4().hex[:8]}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        self._view_file_url = "file:///" + path.replace("\\", "/")
        _log_note("display", f"document too large for SetPage ({len(html) // 1024} KB), opened from {path}")
        self.web_view.LoadURL(self._view_file_url)

    def _remove_view_files(self):
        folder = os.path.join(tempfile.gettempdir(), "AuraReader-view")
        try:
            for name in os.listdir(folder):
                if name.startswith("view-") and name.endswith(".html"):
                    try:
                        os.remove(os.path.join(folder, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _extend_window_if_needed(self, page_num: int):
        """The reader is getting near the last page that is loaded: add the
        next pages after it (appended, so nothing above the cursor changes)."""
        if (not self._windowed or self._combined_pages is None or self._webview_focus_pending
                or not self._combined_pages):
            return
        pages_left = sum(1 for n in self._combined_pages if n > page_num)
        if pages_left > _VIEW_EXTEND_WHEN_PAGES_LEFT:
            return
        last = max(self._combined_pages)
        budget = _VIEW_EXTEND_BYTES
        added = 0
        for n in sorted(p for p, h in self.pages_html.items() if h and p > last):
            size = len(_page_body_fragment(self.pages_html[n]).encode("utf-8"))
            if added and size > budget:
                break
            budget -= size
            self._insert_page_into_document(n)
            added += 1
            if budget <= 0:
                break
        if not any(p > max(self._combined_pages) for p, h in self.pages_html.items() if h):
            self._windowed = False

    def _insert_page_into_document(self, page_num):
        """A page finished OCR in the background: add its section to
        the document already on screen, in order, without reloading."""
        if (self._combined_pages is None or page_num in self._combined_pages
                or self._webview_focus_pending):
            return
        html = self.pages_html.get(page_num)
        if not html:
            return
        fragment = _page_body_fragment(html)
        try:
            self._run_script(f"arInsertPage({int(page_num)}, {json.dumps(fragment)});")
            self._combined_pages.add(page_num)
        except Exception:
            self._combined_pages = None   # rebuild on next navigation

    def _sync_missing_pages(self):
        """Pages that finished OCR while the document was still loading
        couldn't be inserted then - add them now that it has."""
        if self._combined_pages is None:
            return
        limit = max(self._combined_pages) if (self._windowed and self._combined_pages) else None
        for p in sorted(self.pages_html):
            if p not in self._combined_pages and (limit is None or p < limit):
                self._insert_page_into_document(p)

    def _on_cursor_entered_page(self, page_num):
        if page_num == self.current_page or page_num not in self.pages_html:
            return
        self.current_page = page_num
        self.SetStatusText(f"Showing page {page_num} of {self.range_to}.")
        self._extend_window_if_needed(page_num)

    # ---------------------------------------------- Grab Action Key + bookmarks

    GRAB_LAYER_SECONDS = 4.0

    def _reset_bookmarks(self):
        self._bookmarks = []
        self._bookmark_targets = {}
        self._bookmarks_unsaved = False
        self._last_jump = None
        self._grab_until = 0.0

    def _load_bookmarks(self, payload: dict, path, fmt: str):
        """A saved document or OCR-format PDF was opened: take over every
        bookmark stored in it (including ones made by whoever sent the file)."""
        self._bookmarks = bookmarks.clean_bookmarks(payload.get("bookmarks"))
        self._bookmark_targets = {path: fmt} if path else {}
        self._bookmarks_unsaved = False

    def _bookmark_open_note(self) -> str:
        n = len(self._bookmarks)
        if not n:
            return ""
        return (f" {n} bookmark{'s' if n != 1 else ''}. "
                "Press the Grab Action Key, then B, to see them.")

    # -- the layer itself
    def grab_layer_available(self) -> bool:
        return bool(self.pages_html)

    def _grab_layer_active(self) -> bool:
        return time.monotonic() < self._grab_until

    def _grab_arm(self):
        self._grab_until = time.monotonic() + self.GRAB_LAYER_SECONDS

    def _grab_disarm(self):
        self._grab_until = 0.0

    def _grab_cue(self):
        """Confirms the Grab Action Key with one short beep (nothing is spoken)."""
        beep_player.cue()

    def grab_layer_start(self):
        """The Grab Action Key was pressed."""
        if not self.grab_layer_available():
            self.announce("Open a document first.")
            return
        self._grab_arm()
        self._grab_cue()

    def _grab_key_from_page(self, letter: str):
        """The key after the Grab Action Key, reported by the page script."""
        if not self._grab_layer_active():
            return
        self._grab_disarm()
        self.grab_command(letter)

    def grab_command(self, key: str):
        """Runs one command of the layer: a, b, d, esc (cancel) or other."""
        if key == "a":
            self.grab_add_bookmark()
        elif key == "b":
            self.grab_show_bookmarks()
        elif key == "d":
            self.grab_delete_bookmark()
        elif key == "esc":
            self.announce("Cancelled.", interrupt=True)
        else:
            self.announce("Not a grab action. Use A, B or D.", interrupt=True)

    # -- A: add
    @_bookmark_guard
    def grab_add_bookmark(self):
        if not self.pages_html:
            self.announce("Open a document first.")
            return
        self._request_caret("add")

    def _run_script(self, js: str):
        """web_view.RunScript that can never put a dialog on screen. When the
        browser control cannot run a script (still loading, just replaced...)
        wxWidgets itself shows an "Error running JavaScript:" message box, and
        no try/except can stop that. Here the message is switched off, and a
        failure is written to error.log (once per kind) instead."""
        nolog = wx.LogNull()
        try:
            result = self.web_view.RunScript(js)
        except Exception as ex:
            self._note_script_failure(js, f"{type(ex).__name__}: {ex}")
            raise
        finally:
            del nolog
        if isinstance(result, tuple) and result and result[0] is False:
            self._note_script_failure(js, f"returned {result!r}")
        elif result is False:
            self._note_script_failure(js, "returned False")
        return result

    def _note_script_failure(self, js: str, what: str):
        kind = js.strip().split("(")[0][:40]
        seen = vars(self).setdefault("_script_failures_logged", set())
        if kind in seen:
            return
        seen.add(kind)
        _log_note("display", f"a page script could not run ({kind}...): {what}")

    def _read_caret_sync(self):
        """Asks the page where the reading cursor is and reads the answer
        straight back (no address round trip, so nothing can be dropped).
        Returns (answered, info): answered is False if the app could not get
        an answer this way; info is a dict or None (no cursor in the page)."""
        try:
            result = self._run_script("arCaretJson();")
        except Exception:
            return False, None
        if not isinstance(result, tuple) or len(result) != 2:
            return False, None
        ok, out = result
        if not ok or not isinstance(out, str) or not out:
            return False, None
        try:
            data = json.loads(out)
            if isinstance(data, str):
                data = json.loads(data)
        except ValueError:
            return False, None
        if data is None:
            return True, None
        if isinstance(data, dict) and "page" in data and "offset" in data:
            return True, data
        return False, None

    def _request_caret(self, why: str):
        """Asks the page where the reading cursor is, then does what `why`
        says (see _handle_caret). If the answer cannot be read directly, the
        page is asked to send it as a message instead (_on_bookmark_caret)."""
        self._caret_request = why
        answered, info = self._read_caret_sync()
        if answered:
            self._handle_caret(info)
            return
        try:
            self._run_script("arReportCaret();")
        except Exception:
            self._handle_caret(None)

    # -- Alt+N / Alt+P: next / previous bookmark
    @_bookmark_guard
    def bookmark_step(self, direction: int, from_hook: bool = False):
        now = time.monotonic()
        if now - self._last_bookmark_step < 0.25:
            return                      # the hook and the page both saw one key press
        self._last_bookmark_step = now
        if from_hook:
            try:
                self._run_script("if (window.arCancelAltTap) { arCancelAltTap(); }")
            except Exception:
                pass
        if not self.pages_html:
            self.announce("Open a document first.")
            return
        if not self._bookmarks:
            self.announce("This document has no bookmarks. Press the Grab Action Key, then A, to add one.")
            return
        self._request_caret("next" if direction > 0 else "prev")

    @_bookmark_guard
    def _step_from(self, info):
        """The cursor position is known: go to the next/previous bookmark."""
        direction = 1 if self._caret_request == "next" else -1
        if info is not None:
            page, offset = int(info["page"]), int(info["offset"])
        elif self._last_jump is not None:
            page, offset = self._last_jump      # the cursor cannot be read: carry on from the last bookmark visited
        else:
            page, offset = (self.current_page or 0), 0
        found = bookmarks.neighbour(self._bookmarks, page, offset, direction)
        if found is None:
            self.announce("No next bookmark." if direction > 0 else "No previous bookmark.", interrupt=True)
            return
        bm, place, total = found
        self._jump_to_bookmark(bm, f"Bookmark {place} of {total}, {bm['name']}.")

    @_bookmark_guard
    def _on_bookmark_caret(self, raw: str):
        """The page sent where the reading cursor is as a message (the
        fallback of _request_caret)."""
        from urllib.parse import unquote
        info = None
        if raw and raw != "none":
            try:
                info = json.loads(unquote(raw))
                int(info["page"]); int(info["offset"])
            except (ValueError, KeyError, TypeError):
                info = None
        self._handle_caret(info)

    @_bookmark_guard
    def _handle_caret(self, info):
        """The cursor position is known (or None): ask for a bookmark name
        (Grab key, A) or step to the next/previous bookmark (Alt+N / Alt+P)."""
        _log_note("bookmarks", f"{self._caret_request}: cursor at {info!r}")
        if self._caret_request in ("next", "prev"):
            self._step_from(info)
            return
        if info is None:
            # The cursor position could not be read: use the start of the current page.
            if self.current_page is None:
                self.announce("Could not tell where you are in the document.")
                return
            info = {"page": self.current_page, "offset": 0, "context": ""}
        page = int(info["page"])
        dlg = AddBookmarkDialog(self, page, info.get("context", ""))
        _ensure_foreground_for_dialog(self)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                self.announce("Bookmark not saved.")
                return
            name = dlg.get_name()
        finally:
            dlg.Destroy()
        bm = bookmarks.new_bookmark(name, page, int(info["offset"]), info.get("context", ""))
        self._bookmarks.append(bm)
        self._bookmarks = bookmarks.sorted_bookmarks(self._bookmarks)
        problem = self._persist_bookmarks()
        self._bookmarks_unsaved = bool(problem) or not self._bookmark_targets
        msg = f'Bookmark "{bm["name"]}" saved on page {page}.'
        if problem:
            msg += " " + problem
        elif not self._bookmark_targets:
            msg += (" To keep it, save the document with Save/Export Document, as an HTML save "
                    "or as a PDF in OCR format. You will also be asked when you close it.")
        self.announce(msg, interrupt=True)
        wx.CallLater(120, self._focus_after_goto)

    def _persist_bookmarks(self):
        """Writes the bookmark list into every saved file of this document.
        Returns None if all went well, otherwise a short problem sentence."""
        failed = []
        for path, fmt in list(self._bookmark_targets.items()):
            try:
                bookmarks.save_to_file(path, fmt, self._bookmarks)
            except Exception as ex:
                failed.append(f"{os.path.basename(path)} ({type(ex).__name__})")
        if failed:
            return ("The bookmark could not be written into " + ", ".join(failed)
                    + ". Is the file open in another program or read-only?")
        return None

    # -- B: list and go
    @_bookmark_guard
    def grab_show_bookmarks(self):
        if not self.pages_html:
            self.announce("Open a document first.")
            return
        if not self._bookmarks:
            self.announce("This document has no bookmarks. Press the Grab Action Key, then A, to add one.")
            return
        dlg = BookmarkListDialog(self, self._bookmarks, delete_mode=False)
        _ensure_foreground_for_dialog(self)
        try:
            chosen = dlg.get_chosen() if dlg.ShowModal() == wx.ID_OK else None
        finally:
            dlg.Destroy()
        if chosen is None:
            wx.CallLater(120, self._focus_after_goto)
            return
        self._jump_to_bookmark(chosen)

    @_bookmark_guard
    def _jump_to_bookmark(self, bm: dict, label: str = ""):
        """Goes to the bookmark's page, then puts the cursor on its line."""
        page = bm["page"]
        if page not in self.pages_html:
            self.announce(f"Page {page} is not available in this document.")
            return
        already_showing = (page == self.current_page and self._combined_pages is not None
                           and not self._webview_focus_pending)
        if not already_showing:
            self.go_to_page(page)
        # Say what was activated first, at once (cutting off whatever was
        # being read); the cursor lands on the line a moment later and NVDA
        # then reads that line.
        self._last_jump = (int(bm["page"]), int(bm["offset"]))
        self.announce(label or f'Bookmark {bm["name"]}.', interrupt=True)
        # After a dialog closes, keyboard focus is not yet back in the page.
        # NVDA only follows a focus change made while the page really has the
        # keyboard (otherwise it restores its old cursor position when the page
        # regains focus - the cursor stayed on the line the person came from).
        # So: bring focus back first, wait, THEN move the cursor - the same
        # order Find in Document uses.
        self._focus_after_goto()
        wx.CallLater(400 if already_showing else 650, self._finish_bookmark_jump, bm, 0)

    @_bookmark_guard
    def _finish_bookmark_jump(self, bm: dict, tries: int):
        # The page may still be loading after go_to_page: wait for it.
        if self._webview_focus_pending and tries < 15:
            wx.CallLater(150, self._finish_bookmark_jump, bm, tries + 1)
            return
        # Also starts the page's three-second guard that puts the cursor back
        # if Windows handing focus back to the page pulls it to the page top.
        self._focus_after_goto()
        self._run_goto_offset(bm)

    def _run_goto_offset(self, bm: dict):
        try:
            spoken = f"Bookmark {bm['name']}" + (f", {bm['context']}" if bm.get("context") else "")
            result = self._run_script(
                f"arGotoOffset({int(bm['page'])}, {int(bm['offset'])}, {json.dumps(spoken)});")
            if isinstance(result, tuple) and len(result) == 2:
                ok, value = result
                if not ok or value in (False, "false"):
                    _log_note("bookmarks", f"jump to page {bm['page']} offset {bm['offset']} reported: {result!r}")
        except Exception as ex:
            _log_note("bookmarks", f"jump to page {bm['page']} offset {bm['offset']} failed: {type(ex).__name__}: {ex}")

    # -- D: delete
    @_bookmark_guard
    def grab_delete_bookmark(self):
        if not self.pages_html:
            self.announce("Open a document first.")
            return
        if not self._bookmarks:
            self.announce("This document has no bookmarks to delete.")
            return
        dlg = BookmarkListDialog(self, self._bookmarks, delete_mode=True)
        _ensure_foreground_for_dialog(self)
        try:
            dlg.ShowModal()
            remaining = dlg.get_remaining()
        finally:
            dlg.Destroy()
        removed = len(self._bookmarks) - len(remaining)
        if removed:
            self._bookmarks = remaining
            problem = self._persist_bookmarks()
            self._bookmarks_unsaved = bool(problem) or (not self._bookmark_targets and bool(self._bookmarks))
            msg = f"{removed} bookmark{'s' if removed != 1 else ''} deleted."
            self.announce(msg + (" " + problem if problem else ""), interrupt=True)
        else:
            self.announce("No bookmark deleted.", interrupt=True)
        wx.CallLater(120, self._focus_after_goto)

    def go_to_relative(self, delta: int):
        if self.current_page is None:
            self.announce("No page is currently displayed.")
            return
        self.go_to_page(self.current_page + delta)

    # -------------------------------------------------------------- misc

    _VISIBILITY_PROBE_JS = (
        "(function(){try{var b=document.body,cs=getComputedStyle(b);"
        "var r=b.getBoundingClientRect();"
        "return JSON.stringify({len:(b.innerText||'').trim().length,"
        "color:cs.color,bg:cs.backgroundColor,w:window.innerWidth,h:window.innerHeight,"
        "bh:Math.round(r.height)});}catch(e){return JSON.stringify({err:String(e)});}})()"
    )

    def _nudge_webview_repaint(self):
        """Asks the browser control to paint itself again. A WebView2 that
        was hidden, resized or re-shown around the moment a page loaded can
        keep showing nothing (while its accessibility tree - what NVDA
        reads - is perfectly intact) until something forces a repaint."""
        try:
            self.web_view.Refresh()
            self.web_view.Update()
            self.Layout()
            self.SendSizeEvent()
        except Exception:
            pass

    def _force_real_resize_if_needed(self):
        """A document that loads while the window is NOT maximised can stay
        blank: the embedded browser has not yet been given its real size and
        only does so on an actual resize (maximising always worked). So give
        the window a genuine one-pixel resize and put it back; wx then runs
        its normal size handling and the browser takes its proper bounds.
        Nothing to do when maximised, minimised or full screen."""
        try:
            if self.IsMaximized() or self.IsIconized() or self.IsFullScreen():
                return
            w, h = self.GetSize()
            self.SetSize((w, h + 1))
            self.SetSize((w, h))
        except Exception:
            pass

    def _on_frame_resized(self, event):
        """The window was resized, maximised or restored. The reading pane
        is an embedded WebView2 browser; after a big size change it can
        keep its old size or stop painting, so the document looks blank
        (NVDA still reads it, because the page itself is fine). Wait until
        the resizing settles, then lay out again and force a repaint - once
        quickly and once a little later, because WebView2 finishes its own
        resize a moment after the window does."""
        event.Skip()
        if getattr(self, "web_view", None) is None:
            return
        # Only react to a REAL change of the window's size. Repainting
        # itself sends size events (Layout, SendSizeEvent); without this
        # check each repaint scheduled the next one and the reading pane
        # was being resized and repainted over and over, forever, which
        # made keyboard shortcuts and menus sluggish or dead.
        size = tuple(self.GetSize())
        if size == self._last_handled_size:
            return
        self._last_handled_size = size
        try:
            if self._resize_repaint_call is not None:
                self._resize_repaint_call.Stop()
        except Exception:
            pass
        self._resize_repaint_call = wx.CallLater(120, self._repaint_after_resize, True)

    def _repaint_after_resize(self, first_pass):
        self._resize_repaint_call = None
        try:
            if not self.web_view.IsShown():
                return
            self.Layout()
            # Give the browser control two different sizes in a row, so it
            # certainly re-reads its bounds, then let the sizer set the
            # right one again. No Hide/Show: that would drop keyboard focus
            # out of the reading pane.
            w, h = self.web_view.GetSize()
            if w > 4 and h > 4:
                self.web_view.SetSize((w, h - 1))
            self.Layout()
            self.web_view.Refresh()
            self.web_view.Update()
            self._run_script("window.dispatchEvent(new Event('resize'));")
        except Exception:
            return
        # The window's own size is what we compare against from now on, so
        # the size events caused by the steps above are ignored.
        self._last_handled_size = tuple(self.GetSize())
        if first_pass:
            self._resize_repaint_call = wx.CallLater(500, self._repaint_after_resize, False)
        elif self._combined_pages is not None:
            self._check_page_visible()

    def _check_page_visible(self):
        """Runs shortly after the reading document has loaded and checks,
        from inside the page, that what a sighted person should see is
        really there: the page has a real size, and its text colour is
        not the same as its background. Fixes what it can on the spot
        (repaint; forcing black-on-white) and writes anything it had to
        fix to error.log, with the measurements, so a recurrence leaves
        evidence instead of just a blank screen."""
        if self._combined_pages is None:
            return   # a waiting/placeholder page is showing, not the document
        try:
            result = self._run_script(self._VISIBILITY_PROBE_JS)
        except Exception:
            return
        ok, out = (result if isinstance(result, tuple) else (bool(result), ""))
        if not ok or not out:
            return
        try:
            data = json.loads(out)
            if isinstance(data, str):
                data = json.loads(data)
        except Exception:
            return
        if not isinstance(data, dict) or "len" not in data:
            return

        def rgb(text):
            nums = re.findall(r"[\d.]+", str(text))[:3]
            return tuple(float(n) for n in nums) if len(nums) == 3 else None

        problems = []
        if data.get("len", 0) > 0 and (data.get("w", 1) < 100 or data.get("h", 1) < 100):
            problems.append("the reading pane had almost no size")
            wx.CallLater(300, self._nudge_webview_repaint)
        fg, bg = rgb(data.get("color")), rgb(data.get("bg"))
        if fg and bg and data.get("len", 0) > 0 and sum(abs(a - b) for a, b in zip(fg, bg)) < 60:
            problems.append("text colour was almost the same as the background")
            try:
                self._run_script(
                    "document.documentElement.style.setProperty('color-scheme','light','important');"
                    "document.body.style.setProperty('color','#000','important');"
                    "document.body.style.setProperty('background-color','#fff','important');"
                )
            except Exception:
                pass
        if problems:
            self._nudge_webview_repaint()
            try:
                with open(os.path.join(config_manager.get_config_dir(), "error.log"), "a", encoding="utf-8") as f:
                    f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  display check fixed: "
                            f"{'; '.join(problems)} | measured: {out}\n")
            except Exception:
                pass

    def on_webview_loaded(self, event):
        """Fires once a page has actually finished loading (equivalent to
        the browser's own 'onload') - including the very first placeholder
        page ("Upload a PDF to begin.") shown at startup. We only want to
        steal keyboard focus into the document view when this load was for
        a real OCR'd page requested via go_to_page(); grabbing focus for
        the startup placeholder too would pull focus away from the Upload
        PDF button and silently break its Alt+U access key. The
        _webview_focus_pending flag (set only inside go_to_page) is how we
        tell the two cases apart."""
        if self._webview_focus_pending:
            self._webview_focus_pending = False
            self._focus_attempts_left = 20  # ~4 seconds at 200ms apart
            self._focus_webview_robustly()

        if self._pending_find_term is not None:
            term = self._pending_find_term
            self._pending_find_term = None
            self._run_find_in_current_page(term)

        if self._combined_pages is not None:
            # The reading document (not a waiting page) just loaded: make sure
            # it really gets painted, then verify a sighted person can see it.
            wx.CallLater(120, self._force_real_resize_if_needed)
            wx.CallLater(250, self._nudge_webview_repaint)
            wx.CallLater(900, self._check_page_visible)
            wx.CallLater(1400, self._refresh_current_page_indicator_if_needed)

        if self._pending_ocr_args is not None:
            # The "OCR in Progress" loading page from start_ocr has
            # now genuinely finished loading, and focus is being moved
            # onto it (just above) - but starting the background OCR
            # thread immediately here was still causing NVDA to never
            # actually SPEAK this message for fast documents/batches:
            # NVDA needs a real moment after a focus change lands before
            # it starts reading a document, and if the OCR thread
            # finishes and replaces this content with the real first
            # page during that moment, NVDA abandons the "please wait"
            # announcement entirely and just reads whatever settled
            # afterward - so the message was fully visible on screen (as
            # seen in testing) but never actually heard.
            #
            # A short, fixed delay before the OCR work actually begins
            # gives NVDA guaranteed breathing room to notice the focus
            # change and start speaking "OCR in Progress" before there's
            # any chance of it being interrupted by real results coming
            # back. This costs a small, constant delay before OCR
            # starts, negligible next to how long OCR itself takes.
            frm, to, api_key, model_name = self._pending_ocr_args
            self._pending_ocr_args = None
            wx.CallLater(self._PLEASE_WAIT_ANNOUNCE_DELAY_MS, self._start_ocr_thread, frm, to, api_key, model_name)

        # A page-ready callback may have skipped refreshing the live "OCR
        # IN PROGRESS" indicator earlier because a navigation (this one)
        # was still in flight - see _on_page_ready. Now that it's
        # genuinely finished, it's safe to check again.
        self._sync_missing_pages()
        self._refresh_current_page_indicator_if_needed()

    _PLEASE_WAIT_ANNOUNCE_DELAY_MS = 1500

    def _start_ocr_thread(self, frm: int, to: int, api_key: str, model_name: str):
        thread = threading.Thread(
            target=self._ocr_worker, args=(frm, to, api_key, model_name), daemon=True
        )
        thread.start()

    def _force_real_foreground(self) -> bool:
        """Forces this frame to genuinely become the OS-level foreground
        window, using the standard AttachThreadInput technique, and
        returns whether it actually worked.

        Plain self.Raise()/self.SetFocus() rely on Win32's
        SetForegroundWindow, which Windows deliberately restricts: a
        background process very often cannot just steal real foreground
        activation away from whichever window currently holds it -
        notably the terminal this app was launched from. Temporarily
        attaching this thread's input queue to the current foreground
        window's thread is the standard, documented workaround: Windows
        relaxes the restriction between threads that share an input
        queue. Without this, Raise()/SetFocus() can silently do nothing
        at the real OS level even though wx believes they succeeded."""
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        hwnd = self.GetHandle()
        fg_hwnd = user32.GetForegroundWindow()
        if fg_hwnd == hwnd:
            return True

        fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None)
        cur_thread = kernel32.GetCurrentThreadId()
        attached = False
        try:
            if fg_thread and fg_thread != cur_thread:
                attached = bool(user32.AttachThreadInput(fg_thread, cur_thread, True))
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
        except Exception:
            pass
        finally:
            if attached:
                user32.AttachThreadInput(fg_thread, cur_thread, False)

        return user32.GetForegroundWindow() == hwnd

    def _focus_after_goto(self):
        """After Ctrl+Page Up/Down (or any move inside the document that is
        already showing). wx cannot see inside the browser control, so while
        the keyboard really is in the document wx reports "no focused window"
        (None). The full focus routine below would then take focus OFF the
        document and put it on the window frame, so the next shortcut or
        arrow key went nowhere. Only step in when focus is clearly on some
        other control."""
        focused = wx.Window.FindFocus()
        if focused is None or focused is self.web_view:
            return
        self._focus_attempts_left = 6
        self._focus_webview_robustly()

    def _focus_webview_robustly(self):
        """Move keyboard focus into the WebView2 control - robustly, and
        VERIFY it actually landed rather than assuming a single call (or a
        fixed number of blind retries) was enough.

        Earlier attempts at this all fired a fixed sequence - SetFocus()
        once, SetFocus() a few times on a timer, simulating a Tab keypress
        - and then just hoped it worked. None of those were confirmed
        successful in a PyInstaller-built exe. The one thing they were
        missing is verification: none of them actually checked whether
        wx considered the WebView2 control focused afterward. This version
        does - it checks wx.Window.FindFocus() after each attempt, and
        keeps retrying for a few seconds until it either succeeds or gives
        up.

        IMPORTANT: this used to ALSO fire a simulated Tab keypress via
        wx.UIActionSimulator on every attempt, on the theory that a real
        Tab press is what fixes this by hand. That was removed entirely
        after repeated, confirmed real-world failures: UIActionSimulator's
        keypress is a GLOBAL, OS-level synthetic input, not scoped to this
        app's window - it goes to whatever window Windows currently
        considers the true foreground window. Two different attempts at
        gating it (checking wx.GetActiveWindow(), then forcing real
        foreground via AttachThreadInput and checking that) both still
        resulted in the exact same symptom: the keypress leaking to the
        terminal this app was launched from, with NVDA then announcing
        THAT window's title instead of anything in this app. Rather than
        keep trying to make a global keypress safe, it's gone - focus now
        relies purely on repeated, window-scoped SetFocus() calls (which
        can never leak to another application no matter what Windows
        considers foreground) plus _force_real_foreground to genuinely
        raise this window first. If this proves less reliable at landing
        focus in a PyInstaller-built .exe than the old approach was, that
        still needs verifying - but it cannot reproduce this specific
        bug, which is the more serious problem."""
        if wx.Window.FindFocus() is self.web_view:
            return  # already focused - nothing more to do

        self._force_real_foreground()
        self.SetFocus()
        self.web_view.SetFocus()

        self._focus_attempts_left -= 1
        if wx.Window.FindFocus() is not self.web_view and self._focus_attempts_left > 0:
            wx.CallLater(200, self._focus_webview_robustly)

    def on_webview_navigating(self, event):
        """Intercept two kinds of 'navigation' before they actually happen:
        1. navcmd:... - the in-page script (see build_page_html) asking
           to run a shortcut; never a real navigation.
        2. Real http/https links - open in the user's default browser
           instead of navigating away from the OCR'd page (which would
           lose the content)."""
        url = event.GetURL()

        if url.startswith("navcmd:"):
            event.Veto()
            cmd = url[len("navcmd:"):]
            if not cmd.startswith("pageat:"):
                self._mark_user_command()   # a shortcut the person just pressed
            if cmd == "next":
                # Deferred with CallAfter, exactly like every other navcmd
                # below. This handler runs INSIDE WebView2's own
                # navigation-veto callback (the page "navigates" to a fake
                # navcmd: address). go_to_page ends up calling
                # web_view.RunScript / SetPage, and re-entering a COM-hosted
                # WebView2 from inside its own event dispatch is exactly the
                # hazard documented for "goto" below. The menu items
                # (Navigation > Next Page / Previous Page) worked because they
                # call these same methods from a normal wx menu event, not
                # from inside that callback - which is why the shortcuts
                # alone failed.
                wx.CallAfter(self.go_to_relative, +1)
            elif cmd == "prev":
                wx.CallAfter(self.go_to_relative, -1)
            elif cmd.startswith("pageat:"):
                # The reader's cursor crossed into another page's section
                # of the continuous document (see _build_continuous_html) -
                # just keep current_page truthful; no re-render, no speech.
                try:
                    wx.CallAfter(self._on_cursor_entered_page, int(cmd.split(":", 1)[1]))
                except ValueError:
                    pass
            elif cmd == "grabstart":
                # Grab Action Key pressed inside the page (fallback when the
                # system-level hook is not running).
                wx.CallAfter(self.grab_layer_start)
            elif cmd.startswith("grabkey:"):
                wx.CallAfter(self._grab_key_from_page, cmd.split(":", 1)[1])
            elif cmd == "bmnext":
                wx.CallAfter(self.bookmark_step, 1)
            elif cmd == "bmprev":
                wx.CallAfter(self.bookmark_step, -1)
            elif cmd.startswith("bmcaret:"):
                # The page answering "where is the reading cursor?" (see arReportCaret).
                wx.CallAfter(self._on_bookmark_caret, cmd.split(":", 1)[1])
            elif cmd == "first":
                wx.CallAfter(self.on_nav_first, None)   # same reentrancy reasoning as "next" above
            elif cmd == "last":
                wx.CallAfter(self.on_nav_last, None)
            elif cmd == "goto":
                # Deferred with CallAfter rather than calling directly: this
                # handler runs INSIDE WebView2's own navigation-veto
                # callback (triggered by the page's script "navigating" to
                # this fake navcmd: address). Opening a modal dialog
                # (ShowModal) synchronously from inside that callback is a
                # reentrancy hazard - COM-hosted controls like WebView2
                # generally don't tolerate being re-entered while still
                # inside their own event dispatch, which is why this was
                # the one shortcut that didn't work: it's the only one that
                # opens a modal dialog instead of just reloading the page.
                # CallAfter defers the dialog until control has fully
                # returned to the normal event loop, after this callback
                # (and WebView2's own processing of it) has finished.
                wx.CallAfter(self.open_go_to_page_dialog)
            elif cmd == "find":
                # Same reentrancy reasoning as "goto" above - this also
                # opens a modal dialog, so it must be deferred past this
                # WebView2 navigation callback rather than called directly.
                wx.CallAfter(self.open_find_dialog)
            elif cmd == "menu":
                # PopupMenu() also runs its own nested event loop while
                # shown, same reentrancy concern as the modal dialogs above.
                wx.CallAfter(self.open_popup_menu)
            elif cmd == "closedoc":
                # Deferred with CallAfter, same reentrancy reasoning as
                # "goto"/"find"/"menu" above: close_current_document can
                # now open modal dialogs (the save prompt), which is a
                # reentrancy hazard from inside WebView2's own
                # navigation-veto callback.
                wx.CallAfter(self.close_current_document)
            elif cmd == "save":
                # Same reentrancy reasoning as "goto"/"find"/"menu"/
                # "closedoc" above - opens the Save/Export dialog, a
                # modal dialog, so it must be deferred past this
                # WebView2 navigation callback rather than called
                # directly.
                wx.CallAfter(self.on_export_document, None)
            elif cmd == "ask":
                # Same reentrancy reasoning again - opens the Ask About
                # Document dialog, also modal, so also deferred.
                wx.CallAfter(self.on_ask_document, None)
            elif cmd == "speakprogress":
                # Doesn't open a dialog (just speaks a short
                # announcement), so this isn't strictly a reentrancy
                # hazard the way the modal-dialog commands above are -
                # deferred anyway for consistency with the rest of this
                # dispatch table.
                wx.CallAfter(self.on_speak_progress, None)
            elif cmd == "help":
                # Opens the default web browser, not a dialog of this
                # app's own - deferred anyway for consistency with the
                # rest of this dispatch table.
                wx.CallAfter(self.on_open_help, None)
            elif cmd == "okrange":
                # F6 from inside the WebView2 document - see nav_script.
                # on_ok_range itself already no-ops safely (via its own
                # "Please open a document first" / IsShown() checks) if
                # there's nothing for it to do right now, exactly like
                # the existing on_char_hook fallback for this same key.
                wx.CallAfter(self.on_ok_range, None)
            elif cmd == "entiredoc":
                # F9 from inside the WebView2 document - see nav_script.
                # Same safe-no-op reasoning as "okrange" above.
                wx.CallAfter(self.on_ocr_entire, None)
            elif cmd == "open":
                # Ctrl+O from inside the WebView2 document - see
                # nav_script. Deferred with CallAfter, same reentrancy
                # reasoning as "goto"/"find"/"menu"/"closedoc"/"save"/
                # "ask" above: on_upload opens a modal wx.FileDialog,
                # which is a reentrancy hazard from inside WebView2's own
                # navigation-veto callback.
                wx.CallAfter(self.on_upload, None)
            elif cmd == "paste":
                # Ctrl+V from inside the WebView2 document - see
                # nav_script. on_paste_image only touches the clipboard
                # and this app's own state (no modal dialog on the
                # happy path), but it CAN show a plain wx.MessageBox on
                # failure - deferred anyway for the same reentrancy
                # reasoning as everything else in this table.
                wx.CallAfter(self.on_paste_image, None)
            elif cmd == "refine":
                # F5 from inside the WebView2 document - see nav_script.
                # on_refine_images doesn't normally open a dialog, but it
                # CAN show a plain wx.MessageBox (e.g. "only applies to
                # image files") - deferred anyway for the same
                # reentrancy reasoning as everything else in this table.
                wx.CallAfter(self.on_refine_images, None)
            elif cmd == "moveup":
                # Ctrl+Up from inside the WebView2 document - see
                # nav_script. Deferred for the same reentrancy reasoning
                # as everything else here: _move_current_page can show a
                # plain wx.MessageBox-style announce and calls
                # go_to_page, which itself calls web_view.SetPage - all
                # safer run after this navigation-veto callback returns.
                wx.CallAfter(self.on_move_page_up, None)
            elif cmd == "movedown":
                wx.CallAfter(self.on_move_page_down, None)
            elif cmd == "pagenum":
                # F4 from inside the WebView2 document - see nav_script.
                # Deferred for the same reentrancy reasoning as
                # everything else in this table.
                wx.CallAfter(self.on_report_page_number, None)
            return

        if url.startswith("http://") or url.startswith("https://"):
            event.Veto()
            wx.LaunchDefaultBrowser(url)

    def on_close(self, event):
        if event.CanVeto() and not self._closing_for_update and not self._maybe_save_before_closing():
            event.Veto()
            return
        audio_announcer.stop()
        beep_player.stop()
        self._please_wait_timer.Stop()
        self._remove_view_files()
        try:
            self._key_hook.uninstall()
        except Exception:
            pass
        if self.pdf:
            self.pdf.close()
        event.Skip()


class AccessiblePDFReaderApp(wx.App):
    def __init__(self, initial_pdf_path=None, *args, **kwargs):
        # Stored BEFORE calling super().__init__(): wx.App's own
        # constructor calls OnInit() internally, so this needs to already
        # be set by the time OnInit runs and reads it.
        self.initial_pdf_path = initial_pdf_path
        super().__init__(*args, **kwargs)

    def OnInit(self):
        frame = MainFrame(initial_pdf_path=self.initial_pdf_path)
        frame.Show()
        return True
