"""Erase an area in later chapters (admin tool in the reader, 2026-12-05).

The admin draws one or more rectangles on the pages in the reader; the pixels under them (several pages stacked
when a rectangle crosses a page seam in long strip) become reference images. Every page of the chapter/volume the
selection starts in and of every later one is searched for them (OpenCV template matching, as Sempra's ReCancel /
to_cancel2.py does) and each hit is painted over with Sempra's smart fill (ported from sempra
modules/image_viewer.py, unchanged). A hit that runs past the bottom of a page into the top of the next page in the
same folder is filled across both (to_cancel2's boundary fill).

Differences from Sempra, on purpose: pages never leave their folder (write to a temp file next to the page, then
os.replace, so a reader or a scan never sees a page missing), every page that changes is first copied to a backup
folder, and only loose folders are edited (PDF / EPUB / archives are skipped and counted).
"""
import os
import re
import shutil

import cv2
import numpy as np
from PIL import Image, ImageDraw

try:
    import pillow_avif  # noqa: F401 -- registers the AVIF codec with Pillow
except Exception:
    pass

cv2.setNumThreads(2)

MATCH_THRESHOLD = 0.7      # same as Sempra's to_cancel2
MIN_REFERENCE_STD = 6.0    # a flat (one-colour) selection would match everywhere: refused
EDIT_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.avif'}
TMP_SUFFIX = '.kinsho-tmp'


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s)]


# ---------------------------------------------------------------------------
# Smart fill, ported unchanged from sempra/modules/image_viewer.py
# ---------------------------------------------------------------------------

def _sample_border_pixels(pixels, rx, ry, rw, rh, img_w, img_h):
    """
    Sample the 1-pixel-thick border *just outside* the rectangle.
    Returns:
      top, bottom  — lists of (r,g,b), length rw, ordered left→right
      left, right  — lists of (r,g,b), length rh, ordered top→bottom
      top_full     — full image row at y=ry-1, ordered x=0..img_w-1
                     (used for diagonal fill; None entries where out of bounds)
    Pixels that fall outside the image are None and are kept in position
    for top/bottom/left/right so indices stay aligned with rect coords.
    """
    def _get(x, y):
        if 0 <= x < img_w and 0 <= y < img_h:
            c = pixels[x, y]
            return (c[0], c[1], c[2])
        return None

    top    = [_get(rx + i, ry - 1)  for i in range(rw)]
    bottom = [_get(rx + i, ry + rh) for i in range(rw)]
    left   = [_get(rx - 1, ry + j)  for j in range(rh)]
    right  = [_get(rx + rw, ry + j) for j in range(rh)]

    # Full image row just above the selection (for diagonal stamping)
    top_full = [_get(x, ry - 1) for x in range(img_w)]

    return top, bottom, left, right, top_full


def _color_variance(colors):
    """Mean per-channel variance across a list of (r,g,b) tuples."""
    if not colors:
        return 0.0
    n = len(colors)
    means = [sum(c[i] for c in colors) / n for i in range(3)]
    return sum(
        sum((c[i] - means[i]) ** 2 for c in colors) / n
        for i in range(3)
    ) / 3.0


def _lerp_color(a, b, t):
    """Linearly interpolate between two (r,g,b) tuples."""
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _smart_fill(draw, pixels, rx, ry, rw, rh, img_w, img_h):
    """
    Fill the rectangle (rx, ry, rw, rh) using the logic below.
    "Uniform"/"equal" comparisons are median-based and tolerate a small
    minority of outlier cells (see UNIFORM_TOL/EQUAL_TOL/OUTLIER_FRAC
    below) rather than requiring pixel-exact agreement -- real pages carry
    low-level noise and anti-aliasing bleed even where they read as flat
    to the eye.

    Decision tree:
      A. top uniform?
           yes → left uniform?
                   yes → all 4 uniform? → flat fill (median of all 4 borders)
                         else → do nothing (edge of diagonal, ambiguous)
                   no  → left == right cell-by-cell? → Case 1 (V-gradient)
                          else → do nothing
           no  → left uniform?
                   yes → top == bottom cell-by-cell? → Case 2 (H-gradient)
                          else → do nothing
                   no  → find ordered common subsequence in top vs bottom
                          found? → Case 3 (diagonal)
                          else   → do nothing (pattern)
    """
    # A flat "one color" border in a real scanned/re-encoded page is never
    # perfectly flat: it carries two separate, independent kinds of real
    # variation on top of the nominal color --
    #   1. A diffuse, low-level noise floor (~0-25 per channel, often
    #      blue-channel-biased) present everywhere in the border, from
    #      chroma-subsampling artifacts baked in whenever the page was last
    #      a JPEG (even if it's a lossless PNG now).
    #   2. Sharp, localized anti-aliasing bleed (can reach 100+) confined to
    #      the 1-2 cells immediately next to nearby text/art, present only
    #      when a selection's edge sits close to it.
    # Requiring every single sampled cell to agree with one arbitrarily-
    # chosen reference cell (the old approach) fails the whole border over
    # a small minority of contaminated cells either way -- confirmed live
    # against real "visually solid black" borders where a handful of cells
    # reached (5,0,20) purely from #1, and others reached 100+ from #2.
    # Comparing against the group's MEDIAN instead of an arbitrary first
    # cell, and tolerating a small minority of outlier cells outright,
    # handles both at once with one small, still-discriminating tolerance
    # -- a genuinely different real color/region fails this on far more
    # than OUTLIER_FRAC of its cells, not just a stray few.
    UNIFORM_TOL    = 10    # max per-channel diff for a cell to agree with the median
    EQUAL_TOL      = 10    # max per-channel diff for cell-by-cell gradient equality
    DIAG_TOL       = 1     # max per-channel diff for diagonal subseq match
    OUTLIER_FRAC   = 0.12  # fraction of cells allowed to disagree regardless

    def _cell_max_diff(a, b):
        """Max per-channel absolute difference between two (r,g,b) tuples."""
        if a is None or b is None:
            return 999
        return max(abs(a[i] - b[i]) for i in range(3))

    def _median_color(vals):
        """Per-channel median -- unlike a mean, unmoved by a minority of
        far-off outlier cells (JPEG noise / anti-aliasing bleed)."""
        def _med1(channel_vals):
            s = sorted(channel_vals)
            return s[len(s) // 2]
        return tuple(_med1([c[i] for c in vals]) for i in range(3))

    def _is_uniform(arr):
        """True if at least (1 - OUTLIER_FRAC) of the real cells agree
        within UNIFORM_TOL of the group's median color."""
        vals = [c for c in arr if c is not None]
        if len(vals) < 2:
            return True
        med = _median_color(vals)
        outliers = sum(1 for c in vals if _cell_max_diff(c, med) > UNIFORM_TOL)
        return outliers <= max(1, int(len(vals) * OUTLIER_FRAC))

    def _arrays_equal(a, b):
        """True if at least (1 - OUTLIER_FRAC) of paired cells agree
        within EQUAL_TOL cell-by-cell."""
        pairs = [(ca, cb) for ca, cb in zip(a, b)
                 if ca is not None and cb is not None]
        if not pairs:
            return False
        outliers = sum(1 for ca, cb in pairs if _cell_max_diff(ca, cb) > EQUAL_TOL)
        return outliers <= max(1, int(len(pairs) * OUTLIER_FRAC))

    top, bottom, left, right, top_full = _sample_border_pixels(
        pixels, rx, ry, rw, rh, img_w, img_h
    )

    if not top and not left:
        return  # selection is at (0,0) corner with no border to sample

    top_uniform  = _is_uniform(top)
    left_uniform = _is_uniform(left)

    # ------------------------------------------------------------------
    # Flat color: top uniform AND left uniform
    # ------------------------------------------------------------------
    if top_uniform and left_uniform:
        right_uniform  = _is_uniform(right)
        bottom_uniform = _is_uniform(bottom)
        if right_uniform and bottom_uniform:
            # All 4 edges same color → flat fill with the border's median
            # (not a plain average -- a plain mean still gets dragged
            # slightly off-color by whatever minority of outlier/noise
            # cells _is_uniform tolerated; the median ignores them outright)
            all_border = ([c for c in top    if c is not None] +
                          [c for c in bottom if c is not None] +
                          [c for c in left   if c is not None] +
                          [c for c in right  if c is not None])
            # A selection spanning the full image (or otherwise touching
            # all 4 edges with no in-bounds neighbor anywhere) leaves
            # all_border empty -- top/left/right/bottom are each "uniform"
            # only vacuously (no cells to compare). Filling from an empty
            # border used to silently fall back to solid black instead of
            # leaving the selection alone like every other ambiguous case.
            if all_border:
                fill = _median_color(all_border)
                draw.rectangle([rx, ry, rx + rw - 1, ry + rh - 1], fill=fill)
        # else: ambiguous (edge of diagonal) → do nothing
        return

    # ------------------------------------------------------------------
    # Case 1: top uniform, left NOT uniform
    # V-gradient if left == right cell-by-cell
    # → copy left column across all columns
    # ------------------------------------------------------------------
    if top_uniform and not left_uniform:
        if _arrays_equal(left, right):
            for j in range(rh):
                color = left[j] if j < len(left) and left[j] is not None \
                        else ([c for c in left if c is not None] or [(0,0,0)])[-1]
                for i in range(rw):
                    draw.point((rx + i, ry + j), fill=color)
        # else: do nothing
        return

    # ------------------------------------------------------------------
    # Case 2: left uniform, top NOT uniform
    # H-gradient if top == bottom cell-by-cell
    # → copy top row down all rows
    # ------------------------------------------------------------------
    if left_uniform and not top_uniform:
        if _arrays_equal(top, bottom):
            for i in range(rw):
                color = top[i] if i < len(top) and top[i] is not None \
                        else ([c for c in top if c is not None] or [(0,0,0)])[-1]
                for j in range(rh):
                    draw.point((rx + i, ry + j), fill=color)
        # else: do nothing
        return

    # ------------------------------------------------------------------
    # Case 3: both top and left NOT uniform
    # Search for longest ordered common subsequence between top and bottom
    # to find diagonal offset d.
    # ------------------------------------------------------------------
    top_vals    = [c for c in top    if c is not None]
    bottom_vals = [c for c in bottom if c is not None]

    def _find_diagonal_offset(t_arr, b_arr, tol):
        """
        Find offset d such that t_arr matches b_arr shifted by d positions.
        Positive d = b_arr is shifted right relative to t_arr.
        Returns (d, match_length) for the best match, or (None, 0) if none
        found with match_length >= min(len/4, 4).
        """
        n = len(t_arr)
        m = len(b_arr)
        if n == 0 or m == 0:
            return None, 0

        min_match = max(4, min(n, m) // 4)
        best_d      = None
        best_len    = 0

        # Try all offsets d from -(m-1) to +(n-1)
        for d in range(-(m - 1), n):
            match_len = 0
            for i in range(n):
                j = i - d
                if 0 <= j < m:
                    if _cell_max_diff(t_arr[i], b_arr[j]) <= tol:
                        match_len += 1
            if match_len > best_len:
                best_len = match_len
                best_d   = d

        if best_len >= min_match:
            return best_d, best_len
        return None, 0

    d, match_len = _find_diagonal_offset(top_vals, bottom_vals, DIAG_TOL)

    if d is None:
        # No diagonal found → pattern → do nothing
        return

    # Diagonal fill:
    # For each row j (0-indexed from top of selection), compute the
    # accumulated pixel offset from the top border row, then read the
    # full image row at ry-1 shifted by that offset, and paste only
    # the pixels that land inside [rx, rx+rw).
    #
    # Offset accumulation: total shift across rh rows = d pixels.
    # For row j: shift = round(j * d / rh)  — guaranteed to sum to d
    # at j = rh-1 since round(rh-1 * d / rh) ≈ d-1 and we clamp at d.

    # Build top_full as a list (already computed, filter None at edges)
    tf = top_full  # list of length img_w, may contain None at borders

    for j in range(rh):
        shift = round(j * d / max(rh - 1, 1))
        for i in range(rw):
            src_x = rx + i + shift
            # Clamp to image bounds
            src_x = max(0, min(img_w - 1, src_x))
            color = tf[src_x]
            if color is None:
                # Fallback: use nearest available in top_full
                for delta in range(1, img_w):
                    for candidate in [src_x - delta, src_x + delta]:
                        if 0 <= candidate < img_w and tf[candidate] is not None:
                            color = tf[candidate]
                            break
                    if color is not None:
                        break
            if color is not None:
                draw.point((rx + i, ry + j), fill=color)



def _apply_boundary_fill(current_pil, next_pil, rx, ry, rw, rh, rows_in_current, width):
    """A hit that starts in current_pil at row ry and runs into the top rows of next_pil: fill it as one piece
    (ported from sempra/modules/to_cancel2.py)."""
    rows_in_next = rh - rows_in_current
    next_h = next_pil.height
    has_top_margin = ry > 0
    has_bottom_margin = rows_in_next < next_h
    local_h = (1 if has_top_margin else 0) + rh + (1 if has_bottom_margin else 0)
    local_img = Image.new(current_pil.mode, (width, local_h))
    local_ry = 0
    if has_top_margin:
        local_img.paste(current_pil.crop((0, ry - 1, width, ry)), (0, 0))
        local_ry = 1
    local_img.paste(current_pil.crop((0, ry, width, ry + rows_in_current)), (0, local_ry))
    local_img.paste(next_pil.crop((0, 0, width, rows_in_next)), (0, local_ry + rows_in_current))
    if has_bottom_margin:
        local_img.paste(next_pil.crop((0, rows_in_next, width, rows_in_next + 1)), (0, local_ry + rh))
    _smart_fill(ImageDraw.Draw(local_img), local_img.load(), rx, local_ry, rw, rh, width, local_h)
    filled = local_img.crop((rx, local_ry, rx + rw, local_ry + rh))
    current_pil.paste(filled.crop((0, 0, rw, rows_in_current)), (rx, ry))
    next_pil.paste(filled.crop((0, rows_in_current, rw, rh)), (rx, 0))


def _greedy_nms(xs, ys, scores, rw, rh):
    """Best hits first; a hit overlapping an accepted one is dropped (to_cancel2's _greedy_nms)."""
    order = np.argsort(-scores, kind='stable')
    grid, accepted = {}, []
    for x, y in zip(xs[order].tolist(), ys[order].tolist()):
        bx, by = x // rw, y // rh
        clash = any(abs(x - ax) < rw and abs(y - ay) < rh
                    for dbx in (-1, 0, 1) for dby in (-1, 0, 1)
                    for ax, ay in grid.get((bx + dbx, by + dby), ()))
        if not clash:
            accepted.append((x, y))
            grid.setdefault((bx, by), []).append((x, y))
    return accepted


# ---------------------------------------------------------------------------
# Reference and pages
# ---------------------------------------------------------------------------

def page_files(folder):
    """The pages of a loose folder in reading order (as the reader lists them)."""
    return sorted((f for f in os.listdir(folder)
                   if os.path.splitext(f)[1].lower() in EDIT_EXTS | {'.gif'}), key=natural_key)


def build_reference(parts):
    """parts: [(PIL image, (x, y, w, h)), ...] top to bottom (one entry, or several when the selection crosses page
    seams). Returns the grey reference (numpy uint8). Pieces narrower/wider than the first are scaled to its width."""
    pieces = []
    for img, (x, y, w, h) in parts:
        iw, ih = img.size
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(iw, int(x + w)), min(ih, int(y + h))
        if x1 - x0 < 2 or y1 - y0 < 1:
            continue
        pieces.append(img.convert('L').crop((x0, y0, x1, y1)))
    if not pieces:
        raise ValueError('The selection is empty.')
    width = pieces[0].width
    rows = []
    for p in pieces:
        if p.width != width:
            p = p.resize((width, max(1, round(p.height * width / p.width))), Image.LANCZOS)
        rows.append(np.asarray(p, dtype=np.uint8))
    ref = np.vstack(rows)
    if ref.shape[0] < 4 or ref.shape[1] < 4:
        raise ValueError('The selection is too small.')
    if float(ref.std()) < MIN_REFERENCE_STD:
        raise ValueError('The selection is one flat colour: it would match everywhere. Draw it around the logo or text.')
    return ref


def fill_selection(images, parts):
    """Fill one drawn selection exactly where it is (no search): the reader's preview and its Save.
    images: list of PIL images (RGB/RGBA), one per part, top to bottom; parts: [(x, y, w, h), ...] in page pixels.
    The images are changed in place. A selection that crosses one page seam (bottom rows of a page + top rows of the
    next, same width and columns) is filled as one piece, like process_folder does; anything else part by part.
    Returns the filled crop of every part (PIL images, same order), or None for a part that was empty."""
    boxes = []
    for img, (x, y, w, h) in zip(images, parts):
        iw, ih = img.size
        x0, y0 = max(0, int(round(x))), max(0, int(round(y)))
        x1, y1 = min(iw, int(round(x + w))), min(ih, int(round(y + h)))
        boxes.append((x0, y0, x1 - x0, y1 - y0) if x1 - x0 >= 1 and y1 - y0 >= 1 else None)
    if (len(images) == 2 and all(boxes) and images[0].width == images[1].width
            and boxes[0][0] == boxes[1][0] and boxes[0][2] == boxes[1][2]
            and boxes[0][1] + boxes[0][3] >= images[0].height - 1 and boxes[1][1] <= 1):
        (x, y0, w, h0), (_, _, _, h1) = boxes
        h0 = images[0].height - y0                       # snap to the seam
        if images[1].mode != images[0].mode:
            images[1] = images[1].convert(images[0].mode)
        _apply_boundary_fill(images[0], images[1], x, y0, w, h0 + boxes[1][1] + h1, h0, images[0].width)
        boxes = [(x, y0, w, h0), (x, 0, w, boxes[1][1] + h1)]
    else:
        for img, b in zip(images, boxes):
            if b and b[2] >= 2 and b[3] >= 2:
                _smart_fill(ImageDraw.Draw(img), img.load(), b[0], b[1], b[2], b[3], img.width, img.height)
    return [img.crop((b[0], b[1], b[0] + b[2], b[1] + b[3])) if b else None for img, b in zip(images, boxes)]


def save_page(img, original_mode, path, backup_dir):
    """Back up the original page (once) and replace it atomically with img."""
    os.makedirs(backup_dir, exist_ok=True)
    bak = os.path.join(backup_dir, os.path.basename(path))
    if not os.path.exists(bak):
        shutil.copy2(path, bak)
    tmp = path + TMP_SUFFIX
    try:
        _save_like(img, original_mode, path, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _open_rgb(path):
    with Image.open(path) as im:
        mode = im.mode
        img = im.convert('RGBA' if mode in ('RGBA', 'LA', 'PA') or (mode == 'P' and 'transparency' in im.info) else 'RGB')
    return img, mode


def _save_like(img, original_mode, path, dest):
    ext = os.path.splitext(path)[1].lower()
    out = img.convert('L') if original_mode in ('L', '1') else img
    if ext in ('.jpg', '.jpeg'):
        out.convert('RGB').save(dest, 'JPEG', quality=95)
    elif ext == '.png':
        out.save(dest, 'PNG')
    elif ext == '.webp':
        out.save(dest, 'WEBP', quality=95)
    elif ext == '.avif':
        out.save(dest, 'AVIF', quality=90)
    else:
        raise ValueError('Unsupported page format: ' + ext)


def _gray(img):
    return np.asarray(img.convert('L'), dtype=np.uint8)


def process_folder(folder, refs, backup_dir, should_stop=lambda: False):
    """One loose folder on its own (see process_units). Returns (pages_changed, pages_seen)."""
    changed, seen = process_units([(None, folder, backup_dir)], refs, should_stop)
    return sum(changed.values()), seen


def process_units(units, refs, should_stop=lambda: False, on_page=None, edge_pages=None):
    """Search the pages of several loose folders as ONE continuous strip, in the order given (the reader shows
    chapters back to back, so a logo can start at the bottom of a chapter's last page and end on the next
    chapter's first page; searching folder by folder missed every such hit). units: [(key, folder, backup_dir)].
    A changed page is copied into its own folder's backup_dir first, then replaced atomically.
    on_page(key, unit_index) is called before each page. edge_pages=k: only the first k and last k pages of each
    unit are searched (where scan-group logos sit, seams between chapters included: a chapter's last page is
    still joined to the next chapter's first page); a hit that starts on a searched page may still run into the
    page after it. Returns ({key: pages_changed}, pages_searched)."""
    seq = []         # (unit index, file name)
    search = set()   # sequence indexes to search
    for ui, (_key, folder, _bak) in enumerate(units):
        files = page_files(folder)
        start = len(seq)
        seq.extend((ui, f) for f in files)
        for j in range(len(files)):
            if not edge_pages or j < edge_pages or j >= len(files) - edge_pages:
                search.add(start + j)
    changed = {}
    if not refs or not seq:
        return changed, len(search)
    max_ref_h = max(r.shape[0] for r in refs)
    loaded = {}      # sequence index -> [img, original_mode, changed]

    def path_of(i):
        return os.path.join(units[seq[i][0]][1], seq[i][1])

    def load(i):
        if i not in loaded:
            img, mode = _open_rgb(path_of(i))
            loaded[i] = [img, mode, False]
        return loaded[i]

    def flush(i):
        ent = loaded.pop(i, None)
        if not ent or not ent[2]:
            return
        key, _folder, backup_dir = units[seq[i][0]]
        src = path_of(i)
        os.makedirs(backup_dir, exist_ok=True)
        bak = os.path.join(backup_dir, seq[i][1])
        if not os.path.exists(bak):
            shutil.copy2(src, bak)
        tmp = src + TMP_SUFFIX
        try:
            _save_like(ent[0], ent[1], src, tmp)
            os.replace(tmp, src)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        changed[key] = changed.get(key, 0) + 1

    seen = 0
    for i, (ui, name) in enumerate(seq):
        if should_stop():
            break
        if i not in search:
            flush(i)          # it may have been changed by a hit running down from the page before
            continue
        if on_page:
            on_page(units[ui][0], ui)
        seen += 1
        if os.path.splitext(name)[1].lower() == '.gif':
            flush(i)
            continue
        cur = load(i)
        img = cur[0]
        gray = _gray(img)
        h_cur, w_cur = gray.shape
        ext_gray = gray
        nxt = None
        if i + 1 < len(seq) and os.path.splitext(seq[i + 1][1])[1].lower() != '.gif':
            nxt = load(i + 1)
            if nxt[0].width == w_cur:
                rows = min(max_ref_h - 1, nxt[0].height)
                if rows > 0:
                    ext_gray = np.vstack([gray, _gray(nxt[0].crop((0, 0, w_cur, rows)))])
            else:
                nxt = None
        for ref in refs:
            rh, rw = ref.shape
            if rw > w_cur or rh > ext_gray.shape[0]:
                continue
            res = cv2.matchTemplate(ext_gray, ref, cv2.TM_CCOEFF_NORMED)
            ys, xs = np.where(res >= MATCH_THRESHOLD)
            keep = ys < h_cur          # a hit starting in the next page is found on that page's own turn
            xs, ys = xs[keep], ys[keep]
            if xs.size == 0:
                continue
            for x, y in _greedy_nms(xs, ys, res[ys, xs], rw, rh):
                if y + rh <= h_cur:
                    _smart_fill(ImageDraw.Draw(img), img.load(), x, y, rw, rh, w_cur, h_cur)
                    cur[2] = True
                elif nxt is not None:
                    if nxt[0].mode != img.mode:
                        nxt[0] = nxt[0].convert(img.mode)
                    _apply_boundary_fill(img, nxt[0], x, y, rw, rh, h_cur - y, w_cur)
                    cur[2] = True
                    nxt[2] = True
        flush(i)
    for i in list(loaded):
        flush(i)
    return changed, seen
