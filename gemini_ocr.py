"""
gemini_ocr.py
--------------
Sends rendered PDF page image(s) to the Gemini API and asks it to return
the page content as clean, semantic HTML (headings, paragraphs, tables,
lists) so it can be displayed in an embedded browser control and
navigated natively by NVDA's browse mode.

Works for scanned printed text AND handwritten text, since Gemini's
vision models handle both.

Three entry points:
  - ocr_page_to_html(...)      OCR a single page in one API call.
  - ocr_batch_to_html(...)     OCR several pages in ONE API call, to save
                                free-tier daily request quota (RPD). Falls
                                back to per-page calls automatically if the
                                batched response can't be reliably split.
  - ask_about_document(...)    Answers a free-form question about the
                                document's own OCR'd text (the "Ask About
                                Document..." feature) - online-only, no
                                offline equivalent.
"""

from google import genai
from google.genai import types
import time

OCR_RULES = """Apply these rules to every page image you are given:
1. Use real headings (<h1> for the main/largest heading on the page, <h2>, <h3>...) for anything
   that is visually a heading or title. Use <p> for normal paragraphs.
2. Reproduce tables using proper <table><tr><th>/<td> markup, preserving rows and columns exactly
   as shown. Do not flatten tables into plain text.
3. Reproduce lists using <ul>/<ol>/<li> where the source uses bullets or numbering.
4. Transcribe handwriting as accurately as possible into normal text; if a word is truly illegible,
   write [illegible] in its place rather than guessing.
5. Preserve the natural reading order (top-to-bottom, left-to-right, respecting multi-column
   layouts by finishing one column before the next).
6. Do NOT include <html>, <head>, or <body> tags - output only the inner content fragment.
7. Do NOT invent hyperlinks. If you see underlined blue text that looks like a link but you
   cannot determine a URL, just transcribe it as normal text.
8. Do NOT include any commentary, explanation, or markdown code fences - output raw HTML only.
9. If a page is blank or contains no readable content, output: <p>[This page has no readable text.]</p>
"""

SINGLE_PROMPT = (
    "You are an OCR engine for a screen-reader accessible PDF reader used by a blind person.\n"
    "Read the ENTIRE page image (it may be printed or handwritten text, or a mix) and output ONLY\n"
    "a semantic HTML fragment representing the page content.\n\n" + OCR_RULES
)

BATCH_DELIMITER = "===PDF_READER_PAGE_BREAK==="

# Applied to every genai.Client(...) call in this module via
# _make_client - without an explicit timeout, the underlying HTTP
# request to Gemini has no bound at all. If a request ever hangs (a
# dropped or flaky network connection mid-request - not a "server
# returned an error" case, which _is_transient_error/the retry loop
# already handle fine, but a request that never gets ANY response at
# all), the background OCR thread simply blocks forever on that call:
# no exception is ever raised for the retry logic below to catch, so
# no page in that batch is EVER completed, and no error message is
# ever shown - from the reading pane's side, that looks exactly like
# gui.py's go_to_page reporting "Page N is still being processed"
# forever, with no way for it to ever resolve on its own. A bounded
# timeout turns that silent, permanent hang into an ordinary exception
# instead - _is_transient_error/the retry loop, or the per-page "OCR
# failed for this page" fallback, take it from there exactly like any
# other failure.
_REQUEST_TIMEOUT_MS = 60_000  # 60 seconds per individual HTTP request


def _make_client(api_key: str):
    """Every genai.Client(...) construction in this module goes through
    here, so the same explicit timeout (see _REQUEST_TIMEOUT_MS above)
    applies everywhere consistently."""
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=_REQUEST_TIMEOUT_MS))

# How many total attempts (the first try plus this many retries) for an
# API call that fails with what LOOKS like a transient, Google-side
# condition - see _is_transient_error's own docstring for exactly what
# counts. Kept small and the delays short: a genuinely permanent error
# (bad API key, invalid request, etc.) shouldn't sit around retrying
# for a long time before surfacing to the user - this is specifically
# for the "servers are briefly overloaded, try again shortly" case
# Gemini's own error message explicitly describes as temporary.
_MAX_RETRY_ATTEMPTS = 3
_RETRY_DELAY_SECONDS = [2, 5]  # between attempt 1->2 and 2->3


def _is_transient_error(ex: Exception) -> bool:
    """Whether `ex` looks like a temporary, Google-side condition worth
    automatically retrying, rather than a permanent problem (bad API
    key, malformed request, etc.) that will just fail the same way
    again no matter how many times it's retried.

    There's no cleaner, more structured way to tell these apart here -
    the google-genai SDK doesn't currently expose a distinct exception
    type per HTTP status for this call, only a generic Exception whose
    string form happens to contain the underlying REST error's status
    code and text (exactly what's visible in the screenshot-reported
    "503 UNAVAILABLE ... This model is currently experiencing high
    demand" error) - so this pattern-matches against that text.
    Covers HTTP 503/UNAVAILABLE (model overloaded - Gemini's own
    message literally says "please try again later") and HTTP
    429/RESOURCE_EXHAUSTED (rate limit briefly exceeded) - both are
    conditions Google itself frames as temporary."""
    text = str(ex)
    return any(marker in text for marker in (
        "503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
    ))


def _generate_content_with_retry(client, **kwargs):
    """Same as client.models.generate_content(**kwargs), but
    automatically retries (with a short delay - see
    _RETRY_DELAY_SECONDS) if the failure looks transient (see
    _is_transient_error). A non-transient failure, or a transient one
    that still hasn't succeeded after _MAX_RETRY_ATTEMPTS total
    attempts, is raised normally - callers catch and handle it exactly
    as before, this only reduces how often a brief server hiccup
    surfaces as a failed page at all."""
    last_exception = None
    for attempt in range(_MAX_RETRY_ATTEMPTS):
        try:
            return client.models.generate_content(**kwargs)
        except Exception as ex:
            last_exception = ex
            is_last_attempt = attempt == _MAX_RETRY_ATTEMPTS - 1
            if is_last_attempt or not _is_transient_error(ex):
                raise
            time.sleep(_RETRY_DELAY_SECONDS[attempt])
    raise last_exception  # pragma: no cover - loop always returns or raises above


def _clean_html(html: str) -> str:
    html = html.strip()
    if html.startswith("```"):
        html = html.strip("`")
        if html.lower().startswith("html"):
            html = html[4:]
        html = html.strip()
    return html


def ocr_page_to_html(image_png_bytes: bytes, api_key: str, model_name: str = "gemini-flash-lite-latest") -> str:
    """
    Send one page image to Gemini and return an HTML fragment string.
    Automatically retries a couple of times on a transient-looking
    failure (see _generate_content_with_retry) before giving up.
    Raises Exception on ultimate API failure - caller is expected to
    catch and surface a friendly, announced error for that page
    without stopping the rest of the document.
    """
    client = _make_client(api_key)

    response = _generate_content_with_retry(
        client,
        model=model_name,
        contents=[
            types.Part.from_text(text=SINGLE_PROMPT),
            types.Part.from_bytes(data=image_png_bytes, mime_type="image/png"),
        ],
        config=types.GenerateContentConfig(temperature=0.1),
    )

    return _clean_html(response.text or "")


def ocr_batch_to_html(pages: list, api_key: str, model_name: str = "gemini-flash-lite-latest") -> dict:
    """
    OCR several pages in a SINGLE Gemini API call, to save free-tier daily
    request quota (RPD counts requests, not images).

    pages: list of (page_number, png_bytes) tuples, in reading order.
    Returns: dict {page_number: html_fragment}.

    If the model's batched response can't be split back into exactly the
    right number of pages (rare, but possible), this transparently falls
    back to OCRing each page individually so correctness is never
    sacrificed - only the quota saving is lost for that particular batch.
    """
    if len(pages) == 1:
        page_num, img = pages[0]
        return {page_num: ocr_page_to_html(img, api_key, model_name)}

    n = len(pages)
    header = (
        "You are an OCR engine for a screen-reader accessible PDF reader used by a blind person.\n"
        f"You will be given {n} separate page images, in order. For EACH page, independently apply "
        "the following rules (do not merge or blend content across pages):\n\n" + OCR_RULES +
        f"\nOutput format: give the HTML fragment for page 1, then on its own line write exactly:\n"
        f"{BATCH_DELIMITER}\n"
        f"then the HTML fragment for page 2, then the same delimiter line again, and so on - "
        f"exactly {n - 1} delimiter lines total, separating the {n} fragments. "
        "Do not put a delimiter before the first fragment or after the last one. "
        "Do not add any other commentary or numbering of your own."
    )

    contents = [types.Part.from_text(text=header)]
    for i, (page_num, img) in enumerate(pages, start=1):
        contents.append(types.Part.from_text(text=f"--- Page {i} of {n} follows ---"))
        contents.append(types.Part.from_bytes(data=img, mime_type="image/png"))

    try:
        client = _make_client(api_key)
        response = _generate_content_with_retry(
            client,
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(temperature=0.1),
        )
        text = (response.text or "").strip()
        parts = [p.strip() for p in text.split(BATCH_DELIMITER)]
        if len(parts) == n:
            return {
                page_num: _clean_html(fragment)
                for (page_num, _), fragment in zip(pages, parts)
            }
    except Exception:
        pass  # fall through to the safe per-page fallback below

    # Fallback: batching failed, or the model didn't return exactly n
    # fragments. OCR each page individually instead - this costs normal
    # per-page quota for this batch only, but guarantees correct results.
    result = {}
    for page_num, img in pages:
        try:
            result[page_num] = ocr_page_to_html(img, api_key, model_name)
        except Exception as ex:
            result[page_num] = f"<p>OCR failed for this page: {ex}</p>"
    return result


# Conservative character cap on how much of the document's own OCR'd
# text gets sent as context for ask_about_document - keeps a very long
# document's request well within normal context limits and avoids an
# unexpectedly large/slow/expensive request. This is a length of the
# document's PLAIN text (HTML tags already stripped by the caller), not
# raw HTML, so it comfortably covers a substantial document in practice.
ASK_CONTEXT_CHAR_LIMIT = 100_000

ASK_SYSTEM_PROMPT = (
    "You are answering a question about a specific document for a screen-reader user. "
    "You are given the full text of the document (already OCR'd) followed by their "
    "question. Answer using ONLY information actually present in the document text - do "
    "not use outside knowledge to fill gaps. If the document doesn't contain enough "
    "information to answer, say so plainly rather than guessing. Keep the answer concise "
    "and directly responsive to the question - a few sentences for a simple factual "
    "question, more only if the question genuinely requires it. Do not repeat the "
    "question back, and do not include a preamble like \"Based on the document\" - just "
    "answer directly. Respond in plain text only, no markdown formatting, since this will "
    "be read aloud and shown in a plain text box."
)


def ask_about_document(question: str, document_text: str, api_key: str, model_name: str) -> str:
    """Answers a free-form question about the current document's own
    OCR'd content (the "Ask About Document..." feature - see gui.py's
    AskQuestionDialog). `document_text` is the document's plain text
    (HTML tags already stripped by the caller - gui.py's
    _document_plain_text), truncated to ASK_CONTEXT_CHAR_LIMIT if
    needed so a very long document doesn't balloon the request.

    This is an online-only feature by nature - it's a live model call
    requiring both an internet connection and the same Gemini API key
    OCR itself uses - and deliberately has no offline equivalent
    (there's no local model this app could substitute here the way
    Tesseract substitutes for OCR). Raises on failure (no connection,
    invalid key, empty document, etc.) - caller is expected to catch
    and show a friendly, announced error, same pattern as the OCR
    functions above."""
    text = document_text[:ASK_CONTEXT_CHAR_LIMIT]

    client = _make_client(api_key)
    response = _generate_content_with_retry(
        client,
        model=model_name,
        contents=[
            types.Part.from_text(text=ASK_SYSTEM_PROMPT),
            types.Part.from_text(text=f"--- Document text follows ---\n{text}"),
            types.Part.from_text(text=f"--- Question ---\n{question}"),
        ],
        config=types.GenerateContentConfig(temperature=0.2),
    )
    return (response.text or "").strip()
