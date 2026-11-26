"""
AuraReader - entry point.
Run with: python main.py

Can also be launched with a PDF file path as its first command-line
argument - this is what makes "Open with AuraReader" (and setting
AuraReader as the default PDF reader in Windows Settings) actually open
the file you clicked, rather than just launching an empty app. Windows
runs something like main.exe followed by the file's full path in that
case; that path is forwarded straight through to the GUI, which opens
it automatically instead of waiting for the Open Document button to be
pressed.
"""

import os
import sys

# The reading pane is an embedded Edge/WebView2 browser. On some computers
# (older or unusual graphics drivers, virtual machines, remote desktop) its
# GPU-accelerated drawing fails: the page exists - NVDA can read every word
# of it - but nothing is painted, so a sighted person sees a blank pane.
# Software rendering is slightly slower but always paints, and for text
# pages the difference is not noticeable. Must be set BEFORE the browser
# control is created, hence here, before gui is imported. setdefault so a
# value already set in the environment (to turn this off, set the variable
# to a space) wins.
os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--disable-gpu")

from gui import AccessiblePDFReaderApp

if __name__ == "__main__":
    initial_pdf_path = sys.argv[1] if len(sys.argv) > 1 else None
    app = AccessiblePDFReaderApp(initial_pdf_path)
    app.MainLoop()
