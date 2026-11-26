"""
image_refine.py
------------------
"Refine Images" - automatic image cleanup applied to plain image pages
(see pdf_processor.ImageDocument) BEFORE OCR, so a page photographed
at a slight angle, with room/desk background around the paper, or
held sideways/upside-down, comes out straighter, tighter, and
right-side-up before OCR ever sees it - which in turn makes OCR (both
Online/Gemini and Offline/Tesseract) noticeably more accurate on that
page, and makes the resulting saved/exported PDF or Word document's
layout and reading order come out correctly too.

Three independent steps, applied in this order - auto_crop twice,
once before and once after the other two (see refine_image_file):
  1. auto_crop   - crops to the document, found as the single largest
                    CONNECTED region of light, low-saturation pixels -
                    not just any light pixel anywhere in the frame, so
                    a colorful/patterned background (a checkered
                    tablecloth, etc.) doesn't defeat the crop.
  2. deskew      - straightens a slightly rotated ("crooked photo")
                    page, using a classic projection-profile scoring
                    method - numpy + PIL only, no OpenCV needed.
  3. auto_orient - detects and corrects a page that's sideways or
                    upside-down (a 90/180/270 degree turn, as opposed
                    to deskew's much smaller-angle correction), using
                    Tesseract's own orientation-and-script detection
                    (OSD) when Tesseract is installed and confident in
                    its guess; silently skipped otherwise - see that
                    function's own docstring.
  4. auto_crop again - trims the new blank corner padding that step 2
                    and 3's own rotate(expand=True) calls add back in.

refine_image_file(path) is the one public entry point gui.py and
pdf_processor.ImageDocument.refine_pages call - it NEVER modifies or
deletes the original file at `path`; the refined result is always
written to a new file instead, so refining is always safe to try.
"""

import os

import numpy as np
from PIL import Image, ImageOps

try:
    import pytesseract
    _PYTESSERACT_IMPORTABLE = True
except ImportError:
    _PYTESSERACT_IMPORTABLE = False


# ======================================================================
# numpy-only replacements for the few scipy.ndimage functions this module
# used. scipy was an extra dependency that was easy to miss (it was not
# among the packages main.spec checks for, and was missing on the
# developer's own machine: every page then failed with "No module named
# 'scipy'"). Everything below needs only numpy, which is already required.
# Each function is a drop-in for the scipy.ndimage function of the same
# name, limited to the exact arguments this module uses, and was
# verified against scipy's own output.
# ======================================================================
class ndimage:
    """Namespace mimicking the part of scipy.ndimage that image_refine uses."""

    @staticmethod
    def label(mask):
        """Connected regions (4-neighbour), numbered 1..n in raster order
        of their first pixel, like scipy.ndimage.label. Works on runs of
        pixels per row rather than single pixels, so it stays fast."""
        mask = np.asarray(mask, dtype=bool)
        h, w = mask.shape
        labels = np.zeros((h, w), dtype=np.int32)
        parent = [0]

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        prev = []
        for y in range(h):
            padded = np.concatenate(([0], mask[y].astype(np.int8), [0]))
            d = np.diff(padded)
            starts = np.nonzero(d == 1)[0].tolist()
            ends = np.nonzero(d == -1)[0].tolist()
            cur, j = [], 0
            for s, e in zip(starts, ends):
                while j < len(prev) and prev[j][1] <= s:
                    j += 1
                lab, k = 0, j
                while k < len(prev) and prev[k][0] < e:
                    pl = find(prev[k][2])
                    if lab == 0:
                        lab = pl
                    else:
                        rl = find(lab)
                        if rl != pl:
                            parent[max(rl, pl)] = min(rl, pl)
                        lab = min(rl, pl)
                    k += 1
                if lab == 0:
                    lab = len(parent)
                    parent.append(lab)
                cur.append((s, e, lab))
                j = max(j, k - 1)
            for s, e, lab in cur:
                labels[y, s:e] = lab
            prev = cur
        n_ids = len(parent)
        if n_ids == 1:
            return labels, 0
        roots = np.array([find(i) for i in range(n_ids)], dtype=np.int32)
        unique_roots = np.unique(roots[1:])
        remap = np.zeros(n_ids, dtype=np.int32)
        remap[1:] = np.searchsorted(unique_roots, roots[1:]) + 1
        return remap[labels], int(len(unique_roots))

    @staticmethod
    def sum(values, labels, index):
        index = list(index)
        if not index:
            return np.array([])
        counts = np.bincount(labels.ravel(), weights=np.asarray(values).ravel().astype(np.float64),
                             minlength=max(index) + 1)
        return counts[index]

    @staticmethod
    def _cross_neighbours(m):
        p = np.pad(m, 1, mode="constant", constant_values=False)
        return p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:]

    @staticmethod
    def binary_erosion(mask, iterations=1):
        m = np.asarray(mask, dtype=bool)
        for _ in range(iterations):
            up, down, left, right = ndimage._cross_neighbours(m)
            m = m & up & down & left & right
        return m

    @staticmethod
    def _binary_dilation(mask, iterations=1):
        m = np.asarray(mask, dtype=bool)
        for _ in range(iterations):
            up, down, left, right = ndimage._cross_neighbours(m)
            m = m | up | down | left | right
        return m

    @staticmethod
    def binary_opening(mask, iterations=1):
        return ndimage._binary_dilation(ndimage.binary_erosion(mask, iterations), iterations)

    @staticmethod
    def binary_fill_holes(mask):
        m = np.asarray(mask, dtype=bool)
        labels, n = ndimage.label(~m)
        if n == 0:
            return m
        outside = set(np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]])).tolist())
        outside.discard(0)
        is_hole = (labels > 0) & ~np.isin(labels, list(outside))
        return m | is_hole

    @staticmethod
    def maximum_filter(a, size):
        a = np.asarray(a)
        left = size // 2
        right = size - 1 - left
        out = a
        for axis in (0, 1):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (left, right)
            p = np.pad(out, pad, mode="symmetric")
            n = out.shape[axis]
            result = None
            for k in range(size):
                sl = p[k:k + n] if axis == 0 else p[:, k:k + n]
                result = sl if result is None else np.maximum(result, sl)
            out = result
        return out

    @staticmethod
    def gaussian_filter(a, sigma):
        a = np.asarray(a, dtype=np.float32)
        radius = int(4.0 * sigma + 0.5)
        if radius < 1:
            return a
        x = np.arange(-radius, radius + 1, dtype=np.float32)
        kernel = np.exp(-0.5 * (x / sigma) ** 2)
        kernel /= kernel.sum()
        out = a
        for axis in (0, 1):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (radius, radius)
            p = np.pad(out, pad, mode="symmetric")
            n = out.shape[axis]
            acc = np.zeros_like(out, dtype=np.float32)
            for k, wgt in enumerate(kernel):
                acc += wgt * (p[k:k + n] if axis == 0 else p[:, k:k + n])
            out = acc
        return out

    @staticmethod
    def laplace(a):
        a = np.asarray(a, dtype=np.float32)
        p = np.pad(a, 1, mode="symmetric")
        return p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:] - 4 * a

    @staticmethod
    def convolve(a, kernel):
        a = np.asarray(a, dtype=np.float32)
        k = np.asarray(kernel, dtype=np.float32)[::-1, ::-1]
        p = np.pad(a, 1, mode="symmetric")
        h, w = a.shape
        out = np.zeros_like(a)
        for i in range(3):
            for j in range(3):
                if k[i, j] != 0:
                    out += k[i, j] * p[i:i + h, j:j + w]
        return out



def _grayscale_array(image: Image.Image) -> np.ndarray:
    return np.array(image.convert("L"), dtype=np.uint8)


def auto_crop(image: Image.Image, margin: int = 12) -> Image.Image:
    """Crops to the document, identified as the single LARGEST
    CONNECTED region of light, low-saturation ("whitish/grayish")
    pixels - not, as an earlier version of this function did, simply
    every pixel anywhere in the frame that happens to be light-
    colored.

    That distinction matters a lot in practice: a plain white desk or
    wall background is fine either way, but a PATTERNED or colored
    background - a checkered tablecloth is the case that exposed this
    - can easily contain plenty of individually light-colored pixels
    of its own (the light squares of the checker pattern), scattered
    all over the frame. A simple "is this pixel light?" threshold
    can't tell those apart from the actual document at all, and its
    bounding box ends up covering almost the whole photo, background
    included - which is exactly why cropping appeared to do nothing.
    What genuinely distinguishes a real document from a patterned
    background is that the document is ONE large, SOLID, connected
    region, while a pattern's light-colored parts are broken up into
    many small, separate patches by the pattern's own grid or lines.
    Finding the single largest connected light region and cropping to
    ITS bounding box correctly isolates the document even against a
    colorful, patterned surface.

    "Light" here means high brightness (V) AND low saturation (S) in
    HSV, not just high brightness (grayscale) - saturation is what
    lets a plain white/cream document surface be told apart from a
    background that's individually bright but clearly colored (a
    green tablecloth, a blue desk mat), which a pure grayscale
    threshold has no way to do at all.

    Works on a downscaled copy for speed - connected-component
    labeling over a full-resolution photo is unnecessarily slow, and
    finding the document's rough boundary doesn't need full
    resolution, just enough to distinguish "one solid region" from
    "many small ones."

    Deliberately a safe no-op (returns `image` completely unchanged)
    if nothing in the frame is light enough to count as a candidate at
    all, if the largest connected light region is too small a
    fraction of the frame to be confidently the actual document rather
    than a stray fragment, or if that region's bounding box already
    covers nearly the whole frame - there's nothing meaningful to crop
    in any of those cases, and returning the same object avoids a
    pointless re-encode."""
    width, height = image.size
    # Downscaled working copy - large enough to keep line/shape
    # structure meaningful, small enough that connected-component
    # labeling stays fast even on a big photo.
    scale = min(1.0, 900 / max(width, height))
    work_size = (max(1, int(width * scale)), max(1, int(height * scale)))
    small = image.resize(work_size)

    hsv = np.array(small.convert("HSV"))
    saturation = hsv[..., 1].astype(np.int32)
    value = hsv[..., 2].astype(np.int32)
    light_mask = (value > 140) & (saturation < 60)
    if not light_mask.any():
        return image

    labeled, num_regions = ndimage.label(light_mask)
    if num_regions == 0:
        return image

    region_sizes = ndimage.sum(light_mask, labeled, index=range(1, num_regions + 1))
    largest_label = int(np.argmax(region_sizes)) + 1
    largest_size = region_sizes[largest_label - 1]

    # The largest connected light region has to cover a genuinely
    # substantial share of the frame to be confidently "the document"
    # rather than a stray light patch (a highlight, a small light
    # object in the background, etc.) - below this, there's nothing
    # confident enough to crop to.
    if largest_size < 0.05 * light_mask.size:
        return image

    ys, xs = np.where(labeled == largest_label)
    top, bottom = int(ys.min()), int(ys.max())
    left, right = int(xs.min()), int(xs.max())

    inv_scale = 1.0 / scale
    left = max(0, int(left * inv_scale) - margin)
    top = max(0, int(top * inv_scale) - margin)
    right = min(width, int(right * inv_scale) + margin)
    bottom = min(height, int(bottom * inv_scale) + margin)

    if left <= 2 and top <= 2 and right >= width - 2 and bottom >= height - 2:
        return image

    return image.crop((left, top, right, bottom))


def _skew_angle(image: Image.Image, max_angle: float = 15.0, step: float = 0.5) -> float:
    """Straightens a slightly rotated ("crooked photo") page. Classic
    projection-profile method, numpy + PIL only (no OpenCV
    dependency): binarize a downscaled working copy, then for a range
    of candidate angles from -max_angle to +max_angle, rotate that
    working copy and score how "spiky" its horizontal projection
    profile is (the variance of per-row dark-pixel counts) - real,
    upright text lines produce a spikier profile (each row is either
    mostly text or mostly gap) than a crooked one does, so the angle
    with the highest variance is taken as the correction needed.

    Only ever corrects SMALL angles (up to `max_angle` degrees, 15 by
    default, either way) - this is for "photographed slightly
    crooked", not a fully sideways/upside-down page, which
    auto_orient (a separate, coarser 90-degree-step correction)
    handles instead.

    A rotation is only actually applied if BOTH:
      1. the winning angle is at least 0.5 degrees (anything smaller
         wouldn't be visually meaningful even if genuine), AND
      2. its score beats angle 0's own score by a clear, meaningful
         margin (at least 3%) - not merely by being the single highest
         value found across the whole search.
    That second condition is the important one: with dozens of
    candidate angles evaluated, some angle OTHER than 0 having the
    single highest score by pure chance/noise is the norm, not the
    exception, for an image that's already straight (a sparse or
    slightly uneven page, a photo with visible grain, JPEG
    compression, etc. all jitter this score slightly at every angle).
    Blindly taking "whichever one number was largest" - the previous
    behavior - meant an already-straight page routinely got rotated by
    a small, spurious angle anyway: harmless in principle, but
    rotate()'s expand=True then pads the now-tilted rectangle back out
    to an upright bounding box with blank fillcolor, which is exactly
    what shows up as an unwanted white border added along all four
    edges of an image that never actually needed straightening at
    all. Requiring a clear win over the do-nothing baseline keeps
    genuinely crooked pages getting corrected while leaving already-
    straight ones completely alone."""
    gray = _grayscale_array(image)
    # Downscale for speed - the angle search only needs enough
    # resolution to see line structure, not the image's full
    # resolution, and this loop evaluates dozens of candidate angles.
    small = Image.fromarray(gray).resize(
        (max(gray.shape[1] // 2, 1), max(gray.shape[0] // 2, 1))
    )
    binary_u8 = (np.array(small) < 200).astype(np.uint8) * 255

    zero_score = float(np.var((binary_u8 > 127).sum(axis=1)))
    best_angle = 0.0
    best_score = zero_score
    angle = -max_angle
    while angle <= max_angle:
        if angle == 0:
            angle += step
            continue  # already have zero_score above
        rotated_img = Image.fromarray(binary_u8).rotate(
            angle, resample=Image.BILINEAR, fillcolor=0, expand=False
        )
        rotated = np.array(rotated_img) > 127
        row_sums = rotated.sum(axis=1)
        score = float(np.var(row_sums))
        if score > best_score:
            best_score = score
            best_angle = angle
        angle += step

    _MIN_ANGLE_DEGREES = 0.5
    _MIN_IMPROVEMENT_RATIO = 1.03  # winning score must beat angle 0's by at least 3%
    if abs(best_angle) < _MIN_ANGLE_DEGREES or best_score < zero_score * _MIN_IMPROVEMENT_RATIO:
        return 0.0
    return best_angle


def deskew(image: Image.Image, max_angle: float = 15.0, step: float = 0.5) -> Image.Image:
    """See _skew_angle for how the angle is found and when it is
    judged trustworthy enough to apply. Returns `image` unchanged when
    no correction is warranted."""
    angle = _skew_angle(image, max_angle, step)
    if angle == 0.0:
        return image
    # +angle, NOT -angle: _skew_angle returns the angle by which the page
    # must be rotated (PIL's rotate, counter-clockwise positive) to make its
    # text lines level. Rotating by -angle - what this line used to do -
    # turned a page the wrong way and DOUBLED its tilt (a 4 degree tilt came
    # back as 8). It stayed hidden because pages were nearly always already
    # straight by the time it ran.
    return image.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor="white")


def _osd(image: Image.Image):
    """(rotate_degrees_clockwise, confidence, script_name, script_confidence) from Tesseract's
    orientation and script detection, or None when Tesseract/OSD is
    unavailable or failed for this image."""
    if not _PYTESSERACT_IMPORTABLE:
        return None
    try:
        text = pytesseract.image_to_osd(image)
    except Exception:
        return None
    rotate_deg, confidence, script, script_conf = 0, 0.0, "", 0.0
    for line in text.splitlines():
        if line.startswith("Script confidence:"):
            try:
                script_conf = float(line.split(":", 1)[1].strip())
            except ValueError:
                script_conf = 0.0
        elif line.startswith("Script:"):
            script = line.split(":", 1)[1].strip()
        elif line.startswith("Rotate:"):
            try:
                rotate_deg = int(line.split(":", 1)[1].strip())
            except ValueError:
                rotate_deg = 0
        elif line.startswith("Orientation confidence:"):
            try:
                confidence = float(line.split(":", 1)[1].strip())
            except ValueError:
                confidence = 0.0
    return rotate_deg, confidence, script, script_conf


def auto_orient(image: Image.Image, min_confidence: float = 2.0) -> Image.Image:
    """Detects and corrects a page that's sideways or upside-down (a
    90/180/270 degree turn, as opposed to deskew's small-angle
    correction), using Tesseract's own orientation-and-script
    detection (OSD).

    Silently returns `image` completely UNCHANGED if Tesseract isn't
    installed/available (same "gracefully do nothing when the optional
    local-OCR engine isn't present" pattern this app already follows
    everywhere else Tesseract is used - see pdf_processor.py), if OSD
    itself fails outright, or if OSD's own "Orientation confidence"
    score for its guess is below `min_confidence` - a low-confidence
    guess (a nearly blank page, a page with very little text, a photo
    OSD is genuinely unsure about) is exactly the case where blindly
    applying a 90/180/270 degree turn is most likely to be WRONG, and
    a full quarter/half turn applied incorrectly is a far more
    disruptive mistake than just leaving the page as-is and letting a
    person notice and fix it themselves. 2.0 is a conservative floor -
    Tesseract's own confidence values are unbounded and a clean, clear
    page routinely scores well above 5."""
    if not _PYTESSERACT_IMPORTABLE:
        return image
    try:
        osd = pytesseract.image_to_osd(image)
    except Exception:
        return image  # Tesseract present but OSD failed for this particular image - leave as-is

    rotate_deg = 0
    confidence = 0.0
    for line in osd.splitlines():
        if line.startswith("Rotate:"):
            try:
                rotate_deg = int(line.split(":", 1)[1].strip())
            except ValueError:
                rotate_deg = 0
        elif line.startswith("Orientation confidence:"):
            try:
                confidence = float(line.split(":", 1)[1].strip())
            except ValueError:
                confidence = 0.0

    if rotate_deg == 0 or confidence < min_confidence:
        return image
    # Tesseract's "Rotate:" value is how many degrees CLOCKWISE the
    # image needs to be turned to become upright; PIL's rotate() turns
    # COUNTER-clockwise for a positive angle, hence the negation.
    return image.rotate(-rotate_deg, expand=True, fillcolor="white")


def refine_image_file(path: str, output_dir: str = None) -> str:
    """Runs auto_crop -> deskew -> auto_orient -> auto_crop again (in
    that order - cropping first so deskew's angle search isn't wasted
    scoring surrounding background pixels; orienting after deskew
    since it's a separate, coarser whole-image turn; cropping a SECOND
    time at the end to trim the new blank corner padding that
    deskew's/auto_orient's own rotate(expand=True) calls add back in)
    on the image at `path`, and writes the RESULT to a NEW file -
    `path` itself is never modified or deleted, so refining is always
    safe to try, and never destructive to the user's original
    photo/scan.

    Also honors the image's own EXIF orientation tag first (via
    PIL.ImageOps.exif_transpose), if the camera/phone that took the
    photo recorded one - handles the common "photo looks sideways in
    every other viewer too until something respects EXIF" case before
    any of the four steps above even run.

    HONEST LIMIT: auto_orient depends entirely on Tesseract's own
    orientation-and-script detection (OSD) actually being able to read
    the photo well enough to make a confident guess at all - a photo
    that's small, blurry, low-contrast, or has a lot of background
    clutter can leave OSD unable to determine an orientation no matter
    how the image is rotated first, in which case auto_orient safely
    leaves the page exactly as it was (see that function's own
    docstring) rather than guessing. A severely sideways/upside-down
    page in a genuinely hard photo may need to be rotated by hand -
    this refine step improves what it reliably can (background
    cropping, small-angle straightening), but can't substitute for
    OSD actually working on a given photo.

    Returns the new file's path. `output_dir` defaults to an
    "AuraReader-Refined" subfolder created next to the original file;
    pass an explicit `output_dir` to control where refined copies go
    instead (e.g. a temp folder). Raises on failure (corrupt image,
    disk full, etc.) - caller (see pdf_processor.ImageDocument.
    refine_pages) is expected to catch this per-image and leave that
    page's original, unrefined image in place rather than letting one
    bad file abort refining every other page in the batch."""
    image = Image.open(path)
    image = ImageOps.exif_transpose(image)
    image = image.convert("RGB")

    image = auto_crop(image)
    image = deskew(image)
    image = auto_orient(image)
    image = auto_crop(image)

    if output_dir is None:
        output_dir = os.path.join(os.path.dirname(os.path.abspath(path)), "AuraReader-Refined")
    os.makedirs(output_dir, exist_ok=True)

    base = os.path.splitext(os.path.basename(path))[0]
    dest = os.path.join(output_dir, f"{base}_refined.png")
    counter = 2
    while os.path.exists(dest):
        dest = os.path.join(output_dir, f"{base}_refined ({counter}).png")
        counter += 1

    image.save(dest, format="PNG")
    return dest



# ======================================================================
# "Original PDF" support: clean-up of the page image itself, plus a
# per-page quality report. Used ONLY when exporting an image document as
# an Original PDF (see gui.py's _export_original_format_pdf) - the OCR
# path keeps using refine_image_file exactly as before.
# ======================================================================

_MAX_PAGE_LONG_SIDE_PX = 3000  # ~A4 at 255 dpi: sharp enough to read, small enough to email


def sharpness(image: Image.Image) -> float:
    """A blur score: variance of the Laplacian of a grayscale copy
    scaled to a fixed size, so photos of different resolutions are
    comparable. Higher = crisper. A very low value means the text edges
    are smeared, which no sharpening can fully undo."""
    gray = image.convert("L")
    w, h = gray.size
    scale = 1600 / max(w, h)
    if scale < 1.0:
        gray = gray.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    arr = np.asarray(gray, dtype=np.float32)
    return float(ndimage.laplace(arr).var())


def noise_level(image: Image.Image) -> float:
    """Estimated grain/noise (standard deviation, in brightness levels) of
    a photo, from the median response of a Laplacian-difference filter -
    the median, not the mean, so the strong responses at text edges do not
    inflate it. Clean scans and good photos measure well under 2; a phone
    picture taken in dim office light can measure 10 or more."""
    g = np.asarray(image.convert("L"), dtype=np.float32)
    if min(g.shape) < 8:
        return 0.0
    kernel = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], dtype=np.float32)
    r = ndimage.convolve(g, kernel)[2:-2, 2:-2]
    return float(np.median(np.abs(r)) / (0.6745 * 6))


def enhance_scan(image: Image.Image, blur_score: float = None) -> Image.Image:
    """Makes a photographed or scanned page look like a clean scan while
    leaving every logo, stamp, signature and picture in its own colour:

      1. Uneven lighting / shadows are removed by estimating the paper's
         brightness at every point (a large "max" filter that skips
         over ink-sized features, then smoothed) and scaling each pixel
         by how far that paper brightness is from white. The same gain
         is applied to red, green and blue together, so colours keep
         their hue - a blue logo stays blue, a red stamp stays red.
         Features larger than ~10% of the page width (big logos, photos)
         are kept as they are, not mistaken for background.
      2. A gentle black-point stretch makes faint ink darker.
      3. An unsharp mask crisps blurry text; it is applied harder when
         the page measured as soft.

    This improves a mildly blurry or badly lit page noticeably. It
    cannot rebuild detail that was never captured: a page that is
    severely out of focus stays hard to read, which is why the quality
    report (see prepare_original_page) says so instead of pretending."""
    from PIL import ImageFilter

    rgb = image.convert("RGB")

    # 0. Smooth grain BEFORE anything else: sharpening a noisy photo makes
    # the grain as strong as the text (measured: a grainy photo that OCR
    # read at 0.00 after sharpening alone read at 0.90 once smoothed first).
    # Strength follows the measured noise, so clean pages are left alone -
    # smoothing them would only blur good text.
    noise = noise_level(rgb)
    if noise >= 3.0:
        from PIL import ImageFilter as _IF
        rgb = rgb.filter(_IF.GaussianBlur(min(1.5, 0.4 + 0.07 * noise)))
        if noise >= 8.0:
            rgb = rgb.filter(_IF.MedianFilter(3))
    arr = np.asarray(rgb, dtype=np.float32)
    lum = arr @ np.array([0.299, 0.587, 0.114], dtype=np.float32)

    h, w = lum.shape
    scale = 600 / max(w, h)
    sw, sh = max(1, int(w * scale)), max(1, int(h * scale))
    small = np.asarray(Image.fromarray(lum.astype(np.uint8)).resize((sw, sh), Image.BILINEAR), dtype=np.float32)
    size = max(15, sw // 10)
    paper = ndimage.maximum_filter(small, size=size)
    paper = ndimage.gaussian_filter(paper, sigma=size / 2)
    paper = np.asarray(
        Image.fromarray(paper.astype(np.float32), mode="F").resize((w, h), Image.BILINEAR),
        dtype=np.float32,
    )
    gain = np.clip(250.0 / np.maximum(paper, 1.0), 0.8, 3.5)
    out = np.clip(arr * gain[..., None], 0, 255)

    lum2 = out @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    black = min(float(np.percentile(lum2, 0.3)), 45.0)
    if black > 2:
        out = np.clip((out - black) * (255.0 / (255.0 - black)), 0, 255)

    result = Image.fromarray(out.astype(np.uint8), mode="RGB")
    soft = blur_score is not None and blur_score < 60
    radius, percent = (2.0, 190) if soft else (1.3, 120)
    if noise >= 8.0:
        radius, percent = 1.3, 90     # grain was already smoothed; keep sharpening gentle
    return result.filter(ImageFilter.UnsharpMask(radius=radius, percent=percent, threshold=2))


def _crop_with_report(image: Image.Image):
    """auto_crop, plus how much was removed from each side (percent)."""
    before = image.size
    cropped = auto_crop(image)
    if cropped is image:
        return image, {"top": 0, "bottom": 0, "left": 0, "right": 0}
    # auto_crop returns image.crop(box); recover the box by size only
    # (it does not expose it), so side percentages are reported as the
    # total removed per axis, split evenly - good enough to flag a big crop.
    dw = (before[0] - cropped.size[0]) / before[0] * 100
    dh = (before[1] - cropped.size[1]) / before[1] * 100
    return cropped, {"top": dh / 2, "bottom": dh / 2, "left": dw / 2, "right": dw / 2}


# A pixel counts as paper when it is neutral (low colour) and at least this
# bright - both an absolute floor and a share of the page's own brightest
# areas, so paper lying in shadow is still recognised as paper.
_PAPER_MIN_VALUE = 80
_PAPER_REL_BRIGHTNESS = 0.50


def _locate_page(image: Image.Image):
    """Finds the sheet of paper in a photo from its OUTLINE: the largest
    connected bright, low-colour region (paper in shadow is still the
    brightest large neutral area), its holes filled so ink and logos
    inside do not matter, then the tilt of its minimum-area bounding
    rectangle. Far more reliable for a crooked photo on a coloured
    desk than judging tilt from text lines, which the desk's edges
    swamp. Returns (tilt_degrees, scale, mask) or None when the bright
    region is not convincingly a rectangle (e.g. an already full-frame
    scan), so the caller can fall back to the plain crop."""
    w, h = image.size
    sc = min(1.0, 900 / max(w, h))
    small = image.resize((max(1, int(w * sc)), max(1, int(h * sc))))
    hsv = np.asarray(small.convert("HSV")).astype(np.int32)
    sat, val = hsv[..., 1], hsv[..., 2]
    neutral = sat < 70
    if neutral.sum() < 0.05 * neutral.size:
        return None
    bright = np.percentile(val[neutral], 95)
    mask = neutral & (val > max(_PAPER_MIN_VALUE, _PAPER_REL_BRIGHTNESS * bright))
    mask = ndimage.binary_opening(mask, iterations=2)
    labels, n = ndimage.label(mask)
    if n == 0:
        return None
    sizes = ndimage.sum(mask, labels, range(1, n + 1))
    comp = ndimage.binary_fill_holes(labels == (int(np.argmax(sizes)) + 1))
    area = int(comp.sum())
    if area < 0.08 * comp.size:
        return None
    edge = comp & ~ndimage.binary_erosion(comp)
    ys, xs = np.nonzero(edge)
    if len(xs) > 20000:
        keep = np.linspace(0, len(xs) - 1, 20000).astype(int)
        xs, ys = xs[keep], ys[keep]
    xs, ys = xs.astype(np.float32), ys.astype(np.float32)
    best = None
    for deg in np.arange(-30.0, 30.01, 0.5):
        t = np.deg2rad(deg)
        c, s_ = np.cos(t), np.sin(t)
        u = xs * c + ys * s_
        v = -xs * s_ + ys * c
        rect = float((u.max() - u.min()) * (v.max() - v.min()))
        if best is None or rect < best[0]:
            best = (rect, float(deg))
    if area / best[0] < 0.82:
        return None
    return best[1], sc, comp


def _fit_line(points: np.ndarray):
    """Robust straight line through points (N x 2): least squares, then
    repeatedly dropping points that sit far from the line (a thumb, a
    paper clip or a curl bites a notch into one side of the paper outline;
    the straight majority decides the line). Returns (point_on_line,
    unit_direction)."""
    pts = points.astype(np.float64)
    keep = np.ones(len(pts), dtype=bool)
    centre, direction = pts.mean(axis=0), np.array([1.0, 0.0])
    for _ in range(4):
        sel = pts[keep]
        if len(sel) < 8:
            break
        centre = sel.mean(axis=0)
        # principal direction via SVD
        _, _, vt = np.linalg.svd(sel - centre, full_matrices=False)
        direction = vt[0]
        normal = np.array([-direction[1], direction[0]])
        resid = np.abs((pts - centre) @ normal)
        limit = max(1.5, 2.5 * float(np.median(resid[keep])))
        keep = resid <= limit
    return centre, direction


def _line_intersection(p1, d1, p2, d2):
    a = np.array([[d1[0], -d2[0]], [d1[1], -d2[1]]], dtype=np.float64)
    if abs(np.linalg.det(a)) < 1e-9:
        return None
    t = np.linalg.solve(a, np.array([p2[0] - p1[0], p2[1] - p1[1]], dtype=np.float64))
    return p1 + t[0] * d1


def _find_page_quad(comp: np.ndarray):
    """The four real corners of the sheet, from its outline (`comp` is the
    filled paper mask): a straight line is fitted to each side separately
    and neighbouring lines are intersected. A photo taken at an angle makes
    the paper a four-sided shape that is NOT a rectangle (wider at the top
    than the bottom, say); fitting a rectangle around it always leaves some
    background at the corners, which is exactly what showed up as a strip
    of the orange folder in an exported page. Returns corners ordered
    top-left, top-right, bottom-right, bottom-left, in mask coordinates -
    or None when the outline is not convincingly a four-sided sheet (then
    the caller falls back to the rectangle fit)."""
    edge = comp & ~ndimage.binary_erosion(comp)
    ys, xs = np.nonzero(edge)
    if len(xs) < 200:
        return None
    pts = np.stack([xs, ys], axis=1).astype(np.float64)

    # Rough corners: the outline points furthest along each diagonal.
    s_, d_ = pts[:, 0] + pts[:, 1], pts[:, 0] - pts[:, 1]
    rough = np.array([pts[np.argmin(s_)], pts[np.argmax(d_)], pts[np.argmax(s_)], pts[np.argmin(d_)]])
    h, w = comp.shape
    band = 0.03 * max(h, w)

    lines = []
    for i in range(4):
        a, b = rough[i], rough[(i + 1) % 4]
        side = b - a
        length = float(np.hypot(*side))
        if length < 0.1 * max(h, w):
            return None
        u = side / length
        normal = np.array([-u[1], u[0]])
        rel = pts - a
        along = rel @ u / length
        dist = np.abs(rel @ normal)
        sel = pts[(along > 0.08) & (along < 0.92) & (dist < band)]
        if len(sel) < 20:
            return None
        lines.append(_fit_line(sel))

    corners = []
    for i in range(4):
        p = _line_intersection(lines[i - 1][0], lines[i - 1][1], lines[i][0], lines[i][1])
        if p is None:
            return None
        corners.append(p)
    corners = np.array(corners)   # corner i = intersection of side i-1 and side i

    # Sanity: convex, inside (or just outside) the picture, near-right angles,
    # and about the size of the mask it came from.
    margin = 0.05 * max(h, w)
    if (corners[:, 0] < -margin).any() or (corners[:, 0] > w + margin).any() \
            or (corners[:, 1] < -margin).any() or (corners[:, 1] > h + margin).any():
        return None
    cross = []
    for i in range(4):
        e1 = corners[(i + 1) % 4] - corners[i]
        e2 = corners[(i + 2) % 4] - corners[(i + 1) % 4]
        cross.append(e1[0] * e2[1] - e1[1] * e2[0])
        cosang = abs(e1 @ e2) / (np.hypot(*e1) * np.hypot(*e2) + 1e-9)
        if cosang > 0.5:      # corner angle further than 60..120 degrees
            return None
    if not (all(c > 0 for c in cross) or all(c < 0 for c in cross)):
        return None
    x, y = corners[:, 0], corners[:, 1]
    quad_area = 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
    if not (0.85 * comp.sum() <= quad_area <= 1.25 * comp.sum()):
        return None

    # Order: top-left, top-right, bottom-right, bottom-left.
    order_s, order_d = corners[:, 0] + corners[:, 1], corners[:, 0] - corners[:, 1]
    tl, br = corners[np.argmin(order_s)], corners[np.argmax(order_s)]
    tr, bl = corners[np.argmax(order_d)], corners[np.argmin(order_d)]
    ordered = np.array([tl, tr, br, bl])
    if len({tuple(np.round(c, 1)) for c in ordered}) < 4:
        return None
    return ordered


def _perspective_coeffs(dst: np.ndarray, src: np.ndarray):
    """Coefficients for PIL's Image.transform(..., Image.PERSPECTIVE):
    they map each OUTPUT point (dst) to the INPUT point (src) it is copied
    from. Solved from the four corner pairs."""
    rows, rhs = [], []
    for (x, y), (X, Y) in zip(dst, src):
        rows.append([x, y, 1, 0, 0, 0, -x * X, -y * X]); rhs.append(X)
        rows.append([0, 0, 0, x, y, 1, -x * Y, -y * Y]); rhs.append(Y)
    return np.linalg.solve(np.array(rows, dtype=np.float64), np.array(rhs, dtype=np.float64))


def _flatten_quad(image: Image.Image, corners: np.ndarray) -> Image.Image:
    """Cuts the sheet out and flattens it to a true rectangle (the same
    thing phone scanner apps do). Output size: the longer of each pair of
    opposite sides, so no resolution is thrown away."""
    tl, tr, br, bl = corners
    width = int(round(max(np.hypot(*(tr - tl)), np.hypot(*(br - bl)))))
    height = int(round(max(np.hypot(*(bl - tl)), np.hypot(*(br - tr)))))
    width, height = max(width, 16), max(height, 16)
    dst = np.array([[0, 0], [width, 0], [width, height], [0, height]], dtype=np.float64)
    coeffs = _perspective_coeffs(dst, corners)
    flat = image.transform((width, height), Image.PERSPECTIVE, tuple(coeffs), resample=Image.BICUBIC,
                           fillcolor=(255, 255, 255))
    # A hair inward: the paper edge itself is soft and shadowed, and the
    # outline can be a pixel or two off.
    inset_x, inset_y = max(2, int(0.006 * width)), max(2, int(0.006 * height))
    return flat.crop((inset_x, inset_y, width - inset_x, height - inset_y))


def _straighten_and_crop(image: Image.Image):
    """Cuts the page out of its background and straightens it, using
    _locate_page. Returns (image, rotation_degrees, background_percent,
    perspective_corrected) or None if the page could not be located. A
    sheet photographed at an angle is flattened from its four corners
    (perspective_corrected True); otherwise a rotated rectangle is used."""
    loc = _locate_page(image)
    if loc is None:
        return None
    tilt, sc, comp = loc
    # Preferred: the sheet's four real corners, flattened to a rectangle.
    quad = _find_page_quad(comp)
    if quad is not None:
        full = quad / sc
        top_edge = full[1] - full[0]
        top_angle = float(np.degrees(np.arctan2(top_edge[1], top_edge[0])))
        background = round((1 - comp.sum() / comp.size) * 100)
        return _flatten_quad(image, full), top_angle, background, True
    mask_img = Image.fromarray((comp * 255).astype(np.uint8))
    options = []
    for ang in (tilt, -tilt):
        m = mask_img.rotate(ang, expand=True, fillcolor=0, resample=Image.NEAREST)
        bb = m.getbbox()
        options.append(((bb[2] - bb[0]) * (bb[3] - bb[1]), ang, bb, m.size))
    _, ang, bb, msize = min(options, key=lambda o: o[0])
    if abs(ang) < 0.3:
        ang, rotated, bb, msize = 0.0, image, comp_bbox(comp), (comp.shape[1], comp.shape[0])
    else:
        rotated = image.rotate(ang, expand=True, fillcolor=(255, 255, 255), resample=Image.BICUBIC)
    sx, sy = rotated.width / msize[0], rotated.height / msize[1]
    left, top, right, bottom = bb[0] * sx, bb[1] * sy, bb[2] * sx, bb[3] * sy
    inset_x, inset_y = 0.004 * (right - left), 0.004 * (bottom - top)
    box = (int(left + inset_x), int(top + inset_y), int(right - inset_x), int(bottom - inset_y))
    background = round((1 - comp.sum() / comp.size) * 100)
    return rotated.crop(box), ang, background, False


def comp_bbox(comp):
    ys, xs = np.nonzero(comp)
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def prepare_original_page(path: str, output_dir: str, index: int = 1) -> tuple:
    """Everything an "Original PDF" page goes through, from the ORIGINAL
    photo/scan at `path` (never modified):

      EXIF turn -> find the sheet of paper and cut it out, straightened
      (see _straighten_and_crop) -> even out lighting and sharpen
      (enhance_scan) -> fine-tune any small remaining tilt, measured on
      the cleaned page -> make it the right way up (90/180/270, from
      Tesseract OSD) -> checks -> saved as a high-quality JPEG.

    The order matters: tilt measured from text lines is only reliable
    once shadows are gone, since a shaded half of the paper looks like
    ink to the angle search.

    Returns (jpeg_path, report). The report is what lets a blind user
    trust the result without asking a sighted colleague: a dict with
      size, cropped_percent (background removed), skew_degrees,
      rotated_degrees, sharpness_before/after, text_confidence (or None),
      orientation ("upright" | "unverified"), and warnings - plain
      sentences, an empty list when nothing needs a second look."""
    image = Image.open(path)
    image = ImageOps.exif_transpose(image).convert("RGB")
    report = {"warnings": [], "text_confidence": None}

    # Very large phone photos: work at a size that keeps the page sharp
    # without making every step slow.
    image = _shrink(image, 4200)
    base_size = image.size   # fallback crop percentage is measured against THIS size

    located = _straighten_and_crop(image)
    report["perspective"] = False
    if located is not None:
        image, angle, background, report["perspective"] = located
        report["cropped_percent"] = background
    else:
        # Not convincingly a photographed sheet (e.g. an already full-frame
        # scan): fall back to the plain crop; tilt is measured below.
        angle = 0.0
        image, _ = _crop_with_report(image)
        area_kept = (image.width * image.height) / (base_size[0] * base_size[1])
        report["cropped_percent"] = max(0, round((1 - min(1.0, area_kept)) * 100))

    image = _shrink(image, _MAX_PAGE_LONG_SIDE_PX)
    grain = noise_level(image)
    report["noise"] = round(grain, 1)
    s_before = sharpness(image if grain < 3.0 else image.filter(__import__("PIL.ImageFilter", fromlist=["x"]).GaussianBlur(1.2)))
    image = enhance_scan(image, s_before)

    # Turn the page the right way up FIRST: tilt is measured from text
    # lines, which is meaningless while the lines are vertical.
    osd = _osd(_shrink(image, 1400))
    rotated = 0
    if osd and osd[1] >= 2.0:
        rotated = osd[0]
    else:
        # The detector is unsure (or unavailable): ask the OCR itself.
        turn, confident = _orient_by_ocr(image, hint=osd[0] if osd else None)
        if confident:
            rotated = turn
    if rotated:
        image = image.rotate(-rotated, expand=True, fillcolor="white")
    report["rotated_degrees"] = rotated

    # Fine-tune from the text itself: the printed lines are often not quite
    # parallel to the paper's edge. (+residual: see deskew for the sign.)
    residual = _skew_angle(image, max_angle=5.0, step=0.25) if located is not None else _skew_angle(image)
    if residual:
        image = image.rotate(residual, resample=Image.BICUBIC, expand=True, fillcolor="white")
    report["skew_degrees"] = round(abs(angle) + abs(residual), 1)

    s_after = sharpness(image)
    report["sharpness_before"] = round(s_before)
    report["sharpness_after"] = round(s_after)
    report["size"] = image.size
    report.update(_check_page_text(image, "unset"))
    report["page_found"] = located is not None

    w = report["warnings"]
    if report["orientation"] == "unverified":
        w.append("could not confirm the page is the right way up - there is little readable text, "
                 "or Tesseract is not available. Please check this page's orientation another way")
    if s_after < 40:
        w.append("still looks blurry after sharpening, so small text may be hard to read - "
                 "re-photographing it in better light and focus would help")
    if report["text_confidence"] is not None and report["text_confidence"] < 55:
        w.append(f"the text was recognised with low confidence ({report['text_confidence']} out of 100), "
                 "so it may be unclear or very small")
    if not report["page_found"] and report["cropped_percent"] > 25:
        w.append(f"{report['cropped_percent']} percent of the photo was cropped away as background - "
                 "check that no header, logo or signature near the edge was lost")

    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(path))[0]
    dest = os.path.join(output_dir, f"{index:03d}_{base}.jpg")
    _save_jpeg(image, dest)
    return dest, report


def _orient_by_ocr(image: Image.Image, hint=None):
    """Fallback for when Tesseract's orientation detector is unsure
    (typically a page with only a few lines of text): read the page at
    each of the four quarter turns and keep the turn where the most
    words are recognised with good confidence. Text read upside-down or
    sideways produces few confident words, so the right way up wins
    clearly. Returns (clockwise_degrees_to_turn, confident); confident is
    False unless the best turn has at least 4 good words and beats the
    runner-up by a clear margin, in which case no turn should be made."""
    if not _PYTESSERACT_IMPORTABLE:
        return 0, False
    small = _shrink(image, 1800).convert("L")
    scores = []
    for k in range(4):
        turned = small.rotate(-90 * k, expand=True, fillcolor=255)
        try:
            d = pytesseract.image_to_data(turned, output_type=pytesseract.Output.DICT)
        except Exception:
            return 0, False
        good = 0
        for conf, text in zip(d["conf"], d["text"]):
            t = text.strip()
            try:
                c = float(conf)
            except ValueError:
                continue
            if c >= 70 and len(t) >= 3 and any(ch.isalpha() for ch in t):
                good += 1
        scores.append(good)
        if k == 0 and good >= 12:
            return 0, True   # already reads clearly the way it is - no need to try the others
    best = max(range(4), key=lambda k: scores[k])
    # Tesseract's page analysis turns sideways text by itself, so two
    # quarter turns can read equally well (a page needing 90 also reads at
    # 180). The orientation detector's own answer - even when too unsure to
    # act on alone - is a reliable tiebreaker among turns that scored close.
    if hint in (0, 90, 180, 270) and scores[best] >= 4 and scores[hint // 90] >= 0.8 * scores[best]:
        return hint, True
    others = sorted(scores, reverse=True)[1]
    confident = scores[best] >= 4 and scores[best] >= 2 * max(others, 1)
    return best * 90, confident


def _shrink(image: Image.Image, long_side: int) -> Image.Image:
    if max(image.size) <= long_side:
        return image
    f = long_side / max(image.size)
    return image.resize((max(1, int(image.width * f)), max(1, int(image.height * f))), Image.LANCZOS)


_SCRIPT_LANG = {
    "Latin": "eng", "Devanagari": "hin", "Bengali": "ben", "Tamil": "tam", "Telugu": "tel",
    "Kannada": "kan", "Malayalam": "mal", "Gujarati": "guj", "Gurmukhi": "pan", "Oriya": "ori",
}


def _check_page_text(image: Image.Image, known_osd="unset") -> dict:
    """Orientation confirmation + mean text confidence on a reduced copy
    of the FINAL page. Both need Tesseract; without it the results say
    "unverified"/None rather than guessing."""
    out = {"orientation": "unverified", "text_confidence": None}
    if not _PYTESSERACT_IMPORTABLE:
        return out
    small = _shrink(image, 1500)
    osd = _osd(small) if isinstance(known_osd, str) else known_osd
    if osd is not None and osd[0] == 0 and osd[1] >= 2.0:
        out["orientation"] = "upright"
    # Judge the text in ITS OWN script. Measuring a Hindi or Bengali page with
    # the English recogniser gives a meaningless low number, which used to
    # raise a false "text may be unclear" warning on perfectly good pages.
    # If the script is not Latin and its language data is not installed,
    # clarity simply is not judged (None) rather than guessed.
    # Only believe the script guess when Tesseract is itself reasonably sure of
    # it: on a page with little text it will name some script at random, which
    # used to switch off the clarity check on perfectly good English pages.
    script = osd[2] if osd is not None and len(osd) > 3 and osd[3] >= 2.0 else ""
    lang = _SCRIPT_LANG.get(script, "eng")
    judge = True
    if lang != "eng":
        try:
            installed = set(pytesseract.get_languages(config=""))
        except Exception:
            installed = set()
        if lang in installed:
            lang = f"{lang}+eng" if "eng" in installed else lang
        else:
            judge = False
    elif script and script not in _SCRIPT_LANG:
        judge = False          # some other script we have no data for
    try:
        if not judge:
            raise RuntimeError("clarity not judged")
        data = pytesseract.image_to_data(small.convert("L"), lang=lang, output_type=pytesseract.Output.DICT)
        confs = [float(c) for c, t in zip(data["conf"], data["text"]) if t.strip() and float(c) >= 0]
        if len(confs) >= 5:
            out["text_confidence"] = round(sum(confs) / len(confs))
            # Text that reads with high confidence is, by itself, proof the
            # page is the right way up (upside-down text does not).
            if out["orientation"] != "upright" and out["text_confidence"] >= 75:
                out["orientation"] = "upright"
    except Exception:
        pass
    return out


# libjpeg's "optimize" mode needs the whole compressed image to fit in one
# internal buffer; a detailed or grainy photo (typical for phone pictures
# taken in office light) overflows PIL's small default and the save fails
# with "broken data stream when writing image file". This was the cause of
# good photos being added to an Original PDF "exactly as they are": the
# clean-up had worked, only saving its result crashed. optimize is no
# longer used, and the buffer limit is raised as a second line of defence.
from PIL import ImageFile as _ImageFile
_ImageFile.MAXBLOCK = max(_ImageFile.MAXBLOCK, 64 * 1024 * 1024)


def _save_jpeg(image: Image.Image, dest: str) -> None:
    """Saves a page as a high-quality JPEG. Tries full quality first and,
    should the encoder still refuse (extremely noisy image), steps the
    quality down rather than failing the page."""
    last = None
    for quality, subsampling in ((90, 0), (88, 1), (82, 2)):
        try:
            image.save(dest, format="JPEG", quality=quality, subsampling=subsampling, dpi=(255, 255))
            return
        except OSError as ex:
            last = ex
    raise last


def _log_page_failure(path: str, ex: Exception) -> str:
    """Writes the full traceback of a page that could not be cleaned to
    error.log in the app's config folder; returns that path ("" if even
    that fails). Never raises."""
    import traceback
    try:
        import config_manager
        log = os.path.join(config_manager.get_config_dir(), "error.log")
        with open(log, "a", encoding="utf-8") as f:
            import time
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}  Original PDF page: {path} ---\n")
            f.write("".join(traceback.format_exception(type(ex), ex, ex.__traceback__)))
        return log
    except Exception:
        return ""


def _fallback_page(path: str, output_dir: str, index: int, error: Exception = None) -> tuple:
    """A page the full pipeline could not process (corrupt/odd file): keep
    the picture as it is, only honouring its EXIF turn, so the PDF still
    has every page in order. The report says so."""
    image = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    image = _shrink(image, _MAX_PAGE_LONG_SIDE_PX)
    os.makedirs(output_dir, exist_ok=True)
    dest = os.path.join(output_dir, f"{index:03d}_{os.path.splitext(os.path.basename(path))[0]}.jpg")
    _save_jpeg(image, dest)
    why = f" ({type(error).__name__}: {error})" if error is not None else ""
    log = _log_page_failure(path, error) if error is not None else ""
    return dest, {
        "warnings": [f"the automatic clean-up failed{why}, so this page was added exactly as the photo is, "
                     "not cropped, straightened or sharpened"
                     + (f". Details were saved to {log}" if log else "")
                     + ". Please check it another way"],
        "page_found": False, "skew_degrees": 0.0, "rotated_degrees": 0, "cropped_percent": 0,
        "text_confidence": None, "orientation": "unverified", "fallback": True,
    }


def prepare_original_pages(paths: list, output_dir: str, progress=None) -> list:
    """prepare_original_page for every page, a few at a time (each page
    takes several seconds, mostly in numpy/Tesseract work that runs in
    parallel well). Returns [(jpeg_path, report), ...] in the SAME ORDER
    as `paths`. progress(done, total), if given, is called from worker
    threads each time a page finishes. One page failing never stops the
    others - it is added as-is with a warning (see _fallback_page)."""
    from concurrent.futures import ThreadPoolExecutor

    total = len(paths)
    done = 0
    lock = __import__("threading").Lock()

    def one(i_path):
        nonlocal done
        i, path = i_path
        try:
            result = prepare_original_page(path, output_dir, i)
        except Exception as ex:
            result = _fallback_page(path, output_dir, i, ex)
        with lock:
            done += 1
            finished = done
        if progress:
            try:
                progress(finished, total)
            except Exception:
                pass
        return result

    workers = max(1, min(3, (os.cpu_count() or 2), total))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, enumerate(paths, start=1)))


def describe_page(number: int, report: dict) -> str:
    """One plain-language line for a page, written to be read aloud by a
    screen reader: a verdict (looks good / please check) followed by what
    was done and what was measured."""
    warnings = report.get("warnings", [])
    facts = []
    if report.get("fallback"):
        pass
    else:
        if report.get("perspective"):
            facts.append("cut out from its background and flattened, as it was photographed at an angle")
        elif report.get("page_found"):
            facts.append("cut out from its background")
        if report.get("rotated_degrees"):
            facts.append(f"turned upright by {report['rotated_degrees']} degrees")
        if report.get("skew_degrees", 0) >= 0.5:
            facts.append(f"straightened by {report['skew_degrees']} degrees")
        if report.get("noise", 0) >= 3.0:
            facts.append("grain from low light smoothed")
        facts.append("lighting evened out and text sharpened")
        if report.get("text_confidence") is not None and report["text_confidence"] >= 55:
            facts.append(f"text reads clearly at {report['text_confidence']} out of 100")
    verdict = "needs checking" if warnings else "looks good"
    line = f"Page {number} {verdict}."
    if facts:
        line += " " + ", ".join(facts).capitalize() + "."
    if warnings:
        line += " Please note: " + "; ".join(w[0].lower() + w[1:] if w else w for w in warnings) + "."
    return line


def summarize_reports(reports: list) -> str:
    """Headline sentence for the whole document."""
    n = len(reports)
    bad = [i for i, r in enumerate(reports, 1) if r.get("warnings")]
    pages = f"{n} page{'s' if n != 1 else ''}"
    if not bad:
        return f"All {pages} look good."
    which = ", ".join(str(i) for i in bad)
    return f"{pages} saved. {len(bad)} need{'s' if len(bad) == 1 else ''} checking: page{'s' if len(bad) != 1 else ''} {which}."
