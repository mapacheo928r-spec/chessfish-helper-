"""screen vision for a chess board: gdi capture, square sampling, piece templates.

no third-party deps. windows only (ctypes + gdi32).
"""

from __future__ import annotations

import ctypes
import json
from ctypes import wintypes

SRCCOPY = 0x00CC0020
BI_RGB = 0
N = 16            # sample grid per square (also the template resolution)
MARGIN = 0.06     # inner margin of each square, avoids grid lines and coords
OCCUPANCY_MIN = 0.04
LUM_DELTA = 9.0          # mask threshold: catches white-on-light interiors too
SAT_DELTA = 12.0         # a neutral piece on a coloured square differs in chroma
BRIGHT_VOTE = 7.0        # pixel counts as "brighter than square"
DARK_VOTE = 7.0          # pixel counts as "darker than square"
COLOR_DELTA = 10.0
MATCH_MIN = 0.30
MIN_MARGIN = 0.03

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.restype = ctypes.c_int
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]

gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleBitmap.restype = wintypes.HANDLE
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.SelectObject.restype = wintypes.HANDLE
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


gdi32.GetDIBits.restype = ctypes.c_int
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HANDLE, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT]


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def virtual_screen() -> tuple[int, int, int, int]:
    x = user32.GetSystemMetrics(76)
    y = user32.GetSystemMetrics(77)
    w = user32.GetSystemMetrics(78)
    h = user32.GetSystemMetrics(79)
    return x, y, w, h


def grab(rect: tuple[int, int, int, int]) -> tuple[bytes, int]:
    """capture screen rect -> (bgra bytes, stride). top-down rows."""
    x, y, w, h = rect
    w = max(1, int(w))
    h = max(1, int(h))

    screen = user32.GetDC(None)
    if not screen:
        raise OSError("GetDC failed")
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, w, h)
    old = gdi32.SelectObject(mem, bmp)

    ok = gdi32.BitBlt(mem, 0, 0, w, h, screen, int(x), int(y), SRCCOPY)
    if not ok:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)
        raise OSError("BitBlt failed")

    gdi32.SelectObject(mem, old)

    bi = BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = BI_RGB

    buf = ctypes.create_string_buffer(w * h * 4)
    lines = gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)

    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, screen)

    if lines != h:
        raise OSError(f"GetDIBits returned {lines}/{h}")
    return buf.raw, w * 4


def _mean_lum(data: bytes, stride: int, x: float, y: float, w: float, h: float,
              grid: int = 3) -> float:
    """average luminance over a w x h box, sampled on a grid x grid lattice."""
    total = 0.0
    for j in range(grid):
        py = int(y + (j + 0.5) * h / grid)
        row = py * stride
        for i in range(grid):
            px = int(x + (i + 0.5) * w / grid)
            off = row + px * 4
            total += 0.299 * data[off + 2] + 0.587 * data[off + 1] + 0.114 * data[off]
    return total / (grid * grid)


def detect_board_box(data: bytes, stride: int, img_w: int, img_h: int):
    """locate the board by luminance variance profiles.

    inside the board each column/row crosses alternating light and dark
    squares, so its luminance variance is high; the page background around the
    board is flat, so its variance is low. finding the widest high-variance
    band gives the real board bounds — far more reliable than hill-climbing a
    periodic checkerboard score, which cannot distinguish a rect shifted by
    half a square.
    returns (x, y, side) in buffer coords, or None.
    """
    if img_w < 64 or img_h < 64:
        return None

    def lum(px, py):
        off = py * stride + px * 4
        return 0.299 * data[off + 2] + 0.587 * data[off + 1] + 0.114 * data[off]

    step = max(2, min(img_w, img_h) // 96)

    def profile(n, m, along_x):
        vals = []
        for i in range(0, n, step):
            s = 0.0
            s2 = 0.0
            count = 0
            for j in range(0, m, step):
                v = lum(i, j) if along_x else lum(j, i)
                s += v
                s2 += v * v
                count += 1
            if count < 2:
                vals.append((i, 0.0))
                continue
            mean = s / count
            vals.append((i, max(0.0, s2 / count - mean * mean)))
        return vals

    def span(vals, limit):
        if not vals:
            return None
        var = sorted(v for _, v in vals)
        lo = var[int(len(var) * 0.10)]
        peak = var[int(len(var) * 0.90)]
        if peak - lo < 4.0:
            return None
        thresh = lo + (peak - lo) * 0.30
        best = None
        run_start = None
        last = None
        for i, v in vals:
            if v >= thresh:
                if run_start is None:
                    run_start = i
                last = i
            else:
                if run_start is not None:
                    if best is None or (last - run_start) > (best[1] - best[0]):
                        best = (run_start, last)
                    run_start = None
        if run_start is not None and (best is None or (last - run_start) > (best[1] - best[0])):
            best = (run_start, last)
        if not best or best[1] <= best[0]:
            return None
        return best[0], best[1] + step

    xs = span(profile(img_w, img_h, True), img_w)
    ys = span(profile(img_h, img_w, False), img_h)
    if not xs or not ys:
        return None
    bw = xs[1] - xs[0]
    bh = ys[1] - ys[0]
    if bw < 80 or bh < 80:
        return None
    # a chess board is square: average the two spans and centre them
    side = (bw + bh) / 2.0
    cx = (xs[0] + xs[1]) / 2.0
    cy = (ys[0] + ys[1]) / 2.0
    return (cx - side / 2.0, cy - side / 2.0, side)


def checkerboard_score(data: bytes, stride: int, img_w: int, img_h: int,
                       bx: float, by: float, bs: float, grid: int = 3) -> float:
    """how strongly the candidate rect looks like an 8x8 checkerboard.

    the two square colors must separate clearly, and the separation must be
    consistent (medians, not means) so stray pieces do not win. a rect that
    drifts off the board loses the alternation and scores near zero.
    """
    sq = bs / 8.0
    if sq < 6:
        return -1e9
    lums: list[list[float]] = []
    for r in range(8):
        row: list[float] = []
        for c in range(8):
            # sample the four *corners* of the square, not its centre: piece
            # glyphs occupy the middle, so centre samples report piece colour
            # instead of square colour and the score follows the pieces around.
            patch = max(2.0, sq * 0.10)
            probes = []
            for fx in (0.16, 0.84):
                for fy in (0.16, 0.84):
                    x = bx + c * sq + sq * fx - patch / 2
                    y = by + r * sq + sq * fy - patch / 2
                    if x < 0 or y < 0 or x + patch >= img_w or y + patch >= img_h:
                        return -1e9
                    probes.append(_mean_lum(data, stride, x, y, patch, patch, 2))
            probes.sort()
            # median of the corner probes: a piece corner is outvoted
            row.append((probes[0] + probes[1]) / 2.0)
        lums.append(row)

    even: list[float] = []   # (r+c) even squares (light in std chess: a8)
    odd: list[float] = []    # (r+c) odd squares
    for r in range(8):
        for c in range(8):
            (even if (r + c) % 2 == 0 else odd).append(lums[r][c])
    even.sort()
    odd.sort()
    me = even[len(even) // 2]
    mo = odd[len(odd) // 2]
    contrast = abs(me - mo)
    if contrast <= 0:
        return 0.0

    # every square must sit on the expected side of the light/dark split and
    # every neighbour must flip. a rect that drifted (wrong size/phase) breaks
    # this, while a merely slightly-off rect keeps it — so the score stays
    # smooth enough to hill-climb. raising consistency to the 4th power makes
    # a phase-inverted rect (shifted by one square) collapse to ~0 without a
    # hard reject, which used to make the whole search give up.
    good = 0
    total = 0
    mid = (me + mo) / 2
    light_is_bigger = me >= mo
    for r in range(8):
        for c in range(8):
            want_light = (r + c) % 2 == 0
            is_light = (lums[r][c] >= mid) == light_is_bigger
            total += 1
            if is_light == want_light:
                good += 1
            if c + 1 < 8:
                total += 1
                high = want_light == light_is_bigger
                if (lums[r][c] > lums[r][c + 1]) == high:
                    good += 1
            if r + 1 < 8:
                total += 1
                high = want_light == light_is_bigger
                if (lums[r][c] > lums[r + 1][c]) == high:
                    good += 1
    consistency = good / total if total else 0.0

    # 3) the rect edges must sit on the board boundary: a thin band just
    # OUTSIDE each edge is page background (flat), while a band just INSIDE is
    # a chess square. a periodic checkerboard score cannot tell a rect shifted
    # by half a square apart, but this can — a shifted rect puts one edge
    # inside the board and pushes the other onto background.
    def band_var(x0, y0, w, h):
        vals = []
        gx = 3
        gy = 3
        for j in range(gy):
            py = int(y0 + (j + 0.5) * h / gy)
            if py < 0 or py >= img_h:
                return None
            for i in range(gx):
                px = int(x0 + (i + 0.5) * w / gx)
                if px < 0 or px >= img_w:
                    return None
                off = py * stride + px * 4
                vals.append(0.299 * data[off + 2] + 0.587 * data[off + 1]
                            + 0.114 * data[off])
        if len(vals) < 2:
            return None
        m = sum(vals) / len(vals)
        return sum((v - m) ** 2 for v in vals) / len(vals)

    out = sq * 0.35
    mid_lo = sq * 2.0
    mid_len = bs - sq * 4.0
    outside_vars = []
    for bx0, by0, bw, bh in (
        (bx - out, by + mid_lo, out * 0.7, mid_len),
        (bx + bs, by + mid_lo, out * 0.7, mid_len),
        (bx + mid_lo, by - out, mid_len, out * 0.7),
        (bx + mid_lo, by + bs, mid_len, out * 0.7),
    ):
        v = band_var(bx0, by0, bw, bh)
        if v is not None:
            outside_vars.append(v)
    inside_var = band_var(bx + sq * 0.2, by + sq * 0.2,
                          bs - sq * 0.4, bs - sq * 0.4)
    if outside_vars:
        flat = sum(outside_vars) / len(outside_vars)
        # background is flat, the board interior is not: reward the contrast
        ratio = (inside_var or 0.0) / (flat + 25.0)
        return contrast * consistency ** 4 * min(4.0, ratio)

    return contrast * consistency ** 4


def _line_profiles(data: bytes, stride: int, img_w: int, img_h: int,
                   box=None, samples: int = 48, thresh: float = 16.0,
                   x_step: int = 1, y_step: int = 1):
    """fraction of sampled pixels that change sharply along each line.

    a chess board is the only region on a page where *nine* evenly spaced
    lines run the full height and width: the eight square boundaries plus the
    outer frame. unlike a checkerboard colour score, this signature has a
    phase — a rect shifted by a third of a square lands between the lines and
    scores far lower — so it can actually pick the true grid.

    only `samples` rows/columns are probed per line: a real grid line crosses
    every one of them, so the fraction is already 1.0 and probing more costs
    time without adding information.
    """
    x0, y0, x1, y1 = box if box else (0, 0, img_w, img_h)
    x0 = max(0, int(x0)); y0 = max(0, int(y0))
    x1 = min(int(x1), img_w - 2); y1 = min(int(y1), img_h - 2)
    if x1 - x0 < 32 or y1 - y0 < 32:
        return [], []

    ystep = max(1, (y1 - y0) // samples)
    xstep = max(1, (x1 - x0) // samples)
    rows = list(range(y0, y1, ystep))
    cols = list(range(x0, x1, xstep))
    if not rows or not cols:
        return [], []

    vx = []
    inv = 1.0 / len(rows)
    for x in range(x0, x1 + 1, max(1, x_step)):
        hit = 0
        off = x * 4
        for y in rows:
            o = y * stride + off
            a = data[o + 2] * 0.299 + data[o + 1] * 0.587 + data[o] * 0.114
            o4 = o + 4
            b = data[o4 + 2] * 0.299 + data[o4 + 1] * 0.587 + data[o4] * 0.114
            if abs(b - a) > thresh:
                hit += 1
        vx.append((x, hit * inv))

    vy = []
    inv = 1.0 / len(cols)
    for y in range(y0, y1 + 1, max(1, y_step)):
        base = y * stride
        hit = 0
        for x in cols:
            o = base + x * 4
            a = data[o + 2] * 0.299 + data[o + 1] * 0.587 + data[o] * 0.114
            o4 = o + stride
            b = data[o4 + 2] * 0.299 + data[o4 + 1] * 0.587 + data[o4] * 0.114
            if abs(b - a) > thresh:
                hit += 1
        vy.append((y, hit * inv))
    return vx, vy


def _peaks(prof, minv: float):
    out = []
    for i in range(1, len(prof) - 1):
        x, s = prof[i]
        if s >= minv and s >= prof[i - 1][1] and s > prof[i + 1][1]:
            out.append((x, s))
    return out


def _fit_nine_lines(pl):
    """fit s0 + k*d to the nine strongest evenly spaced lines.

    anchored on the strongest peak, guesses the step from neighbour
    distances, then least-squares fits. keeps this linear instead of the
    quadratic step sweep, which cost ~1.5 s per call.
    """
    if len(pl) < 5:
        return None
    pl = sorted(pl)
    pos = {x: s for x, s in pl}
    strong = sorted(pl, key=lambda t: -t[1])[:24]
    gaps = []
    xs = [x for x, _ in pl]
    for i in range(len(xs) - 1):
        d = xs[i + 1] - xs[i]
        if 24 <= d <= 120:
            gaps.append(d)
    if not gaps:
        return None
    gaps.sort()
    guess = gaps[len(gaps) // 2]

    def window(anchor, step):
        tot = 0.0
        got = []
        for k in range(9):
            want = anchor + k * step
            hit = None
            for d in range(-2, 3):
                if want + d in pos:
                    hit = (want + d, pos[want + d])
                    break
            if hit is None:
                return None
            tot += hit[1]
            got.append(hit[0])
        return tot / 9.0, got

    best = None
    for anchor, _ in strong:
        for step_guess in {guess, guess - 1, guess + 1}:
            for anchor_k in range(0, 9):
                a = anchor - anchor_k * step_guess
                w = window(a, step_guess)
                if w and (best is None or w[0] > best[0]):
                    best = (w[0], w[1])
    if best is None:
        return None

    # least squares on the nine confirmed line positions: start + k * step
    pts = best[1]
    n = len(pts)
    mk = sum(range(n)) / n
    mpos = sum(pts) / n
    num = sum((k - mk) * (p - mpos) for k, p in enumerate(pts))
    den = sum((k - mk) ** 2 for k in range(n))
    if den == 0:
        return None
    step = num / den
    start = mpos - step * mk
    return (best[0], start, step)


def _nine_line_run(pl, lo: int = 24, hi: int = 120):
    """kept for callers that need the old exhaustive search."""
    if len(pl) < 4:
        return None
    pos = {x: s for x, s in pl}
    tol = 2
    best = None
    for s0, _ in pl:
        for step in range(lo, hi + 1):
            total = 0.0
            for k in range(9):
                want = s0 + k * step
                hit = None
                for d in range(-tol, tol + 1):
                    if want + d in pos:
                        hit = pos[want + d]
                        break
                if hit is None:
                    break
                total += hit
            else:
                cand = (total / 9.0, s0, step)
                if best is None or cand[0] > best[0]:
                    best = cand
    return best


def autocalibrate(data: bytes, stride: int, img_w: int, img_h: int, box=None):
    """find the board from the nine-line grid signature.

    vertical lines are found first (they are unambiguous: a board column runs
    the whole height, while page text rows are short), then horizontal lines
    are searched *inside* that x span only — averaging across the full width
    was why the old detector could not see them at all.

    returns (x, y, side) in buffer coords, or None.
    """
    # pass 1: coarse scan of the whole frame for vertical boundaries
    vx, _ = _line_profiles(data, stride, img_w, img_h, box, samples=64)
    run = _fit_nine_lines(_peaks(vx, 0.45))
    if not run:
        return None
    _, x0f, stepx = run
    x0 = int(round(x0f))
    x1 = int(round(x0f + 8 * stepx))
    if stepx < 24 or x1 >= img_w:
        return None

    # pass 2: horizontal boundaries, measured only across the board's columns
    inset = max(2, int(stepx // 8))
    _, vy = _line_profiles(data, stride, img_w, img_h,
                           (x0 + inset, 0, x1 - inset, img_h), samples=64)
    hrun = _fit_nine_lines(_peaks(vy, 0.55))
    if not hrun:
        return None
    _, y0f, stepy = hrun
    y0 = int(round(y0f))
    y1 = int(round(y0f + 8 * stepy))
    if stepy < 24 or y1 >= img_h:
        return None

    # square cells: the two axes must agree. a tiny difference is normal
    # (borders vs interior); a big one means a run latched onto the wrong lines.
    side = (stepx + stepy) / 2.0
    if abs(stepx - stepy) > max(4.0, side * 0.06):
        return None
    return (float(x0), float(y0), float(round(side * 8)))


def autocalibrate_best(data: bytes, stride: int, img_w: int, img_h: int,
                       tries: int = 3, delay: float = 0.0):
    """autocalibrate, retrying until a full nine-line grid is confirmed."""
    import time as _time
    for i in range(max(1, tries)):
        res = autocalibrate(data, stride, img_w, img_h)
        if res:
            return res
        if i + 1 < tries and delay:
            _time.sleep(delay)
    return None


def autocalibrate_live(grab_fn, w: int, h: int, tries: int = 4,
                       delay: float = 0.12):
    """autocalibrate against fresh captures, retrying through page reflow.

    a single grab can land while the page is still settling (an ad loads and
    the board is resized a moment later), and one failed attempt must not be
    reported as "no board found". re-capturing is cheap next to a wrong rect.
    `grab_fn` returns (data, stride) for a (0, 0, w, h) capture.
    """
    import time as _time
    for i in range(max(1, tries)):
        try:
            data, stride = grab_fn()
        except Exception:
            data, stride = None, 0
        if data:
            res = autocalibrate(data, stride, w, h)
            if res:
                return res
        if i + 1 < tries:
            _time.sleep(delay)
    return None


def refine_board_rect(data: bytes, stride: int, area, hint, grid: int = 3):
    """locate the board inside `area` (screen rect the grab came from).

    `hint` is the user's dragged (x, y, side). searches a small window of
    offsets and sizes and maximises checkerboard contrast, fixing drags that
    are slightly too large/small/misplaced — which stretch the sampling grid
    and make whole ranks read as empty.
    returns (x, y, side) in screen coords, or `hint` when detection is weak.
    """
    ax, ay, aw, ah = area
    hx, hy, hs = hint

    def score(sx, sy, side):
        return checkerboard_score(data, stride, aw, ah, sx - ax, sy - ay, side, grid)

    best_x, best_y, best_s = hx, hy, hs
    best = score(best_x, best_y, best_s)

    # 1) detect the real board bounds from luminance-variance profiles: the
    # board is the only region whose columns/rows alternate, so this pins the
    # true edges. the old hill-climb on a periodic checkerboard score could not
    # tell a rect shifted by half a square from the truth (it scored identically).
    box = detect_board_box(data, stride, aw, ah)
    if box:
        dx, dy, dside = box
        cand = score(ax + dx, ay + dy, dside)
        if cand > max(best * 1.05, best + 2.0):
            # an edge-detected box is trustworthy: use it as-is. hill-climbing
            # from here only made results worse (it follows the pieces).
            return (round(ax + dx), round(ay + dy), round(dside))

    # 2) local refinement: sub-square position and size, guided by the checker
    # score, so small detection errors are corrected.
    for pos_frac, pos_rad in ((0.03, 3), (0.012, 2), (0.005, 2), (0.002, 1)):
        ps = hs * pos_frac
        cx, cy = best_x, best_y
        for i in range(-pos_rad, pos_rad + 1):
            for j in range(-pos_rad, pos_rad + 1):
                v = score(cx + i * ps, cy + j * ps, best_s)
                if v > best:
                    best, best_x, best_y = v, cx + i * ps, cy + j * ps
        cs = best_s
        ss = cs * 0.015
        for k in range(-4, 5):
            v = score(best_x, best_y, cs + k * ss)
            if v > best:
                best, best_s = v, cs + k * ss

    if best <= 0:
        return hint
    return (round(best_x), round(best_y), round(best_s))


def sample_square(data: bytes, stride: int, sx: int, sy: int, sw: int, sh: int, n: int = N):
    mx = sw * MARGIN
    my = sh * MARGIN
    iw = sw - 2 * mx
    ih = sh - 2 * my
    out = []
    for j in range(n):
        py = int(sy + my + (j + 0.5) * ih / n)
        row = py * stride
        for i in range(n):
            px = int(sx + mx + (i + 0.5) * iw / n)
            off = row + px * 4
            out.append((data[off + 2], data[off + 1], data[off]))
    return out


def analyze_square(samples, n: int = N):
    """-> (color 'w'/'b'/None, coverage, bg_lum, mask list).

    Two different signals are combined, because either one alone misreads a
    real theme:

    * chroma. chess.com's light square is (235,236,208) and its dark square
      (115,149,82) — saturation 28 and 67. Both piece sets are neutral grey:
      white (249,249,249), black (91,89,88), saturation 0-4. So "saturation
      collapsed relative to the square" marks piece pixels robustly, on light
      and dark squares alike.
    * luminance step, for monochrome themes where squares are grey too.

    The *colour* of the piece is the modal colour of its masked pixels, not the
    mean. The mean is polluted by pixels that sit on the square's own colour
    (the mask is generous near the edges) and by the thin dark outline of a
    white piece; on a light square that dragged the average below the square and
    a whole rank of white pawns was read as black. The modal colour is the
    piece body: 252 for white, 92 for black, against every square colour.
    """
    lums = [0.299 * r + 0.587 * g + 0.114 * b for (r, g, b) in samples]
    sats = [max(r, g, b) - min(r, g, b) for (r, g, b) in samples]

    # border pixels describe the empty square (pieces never touch the edge)
    border_l = [lums[j * n + i] for j in range(n) for i in range(n)
                if j == 0 or j == n - 1 or i == 0 or i == n - 1]
    border_s = [sats[j * n + i] for j in range(n) for i in range(n)
                if j == 0 or j == n - 1 or i == 0 or i == n - 1]
    border_l.sort()
    border_s.sort()
    bg = border_l[len(border_l) // 2]
    bg_sat = border_s[len(border_s) // 2]

    chroma_cut = bg_sat - SAT_DELTA
    colored = bg_sat >= SAT_DELTA
    mask = [0] * (n * n)
    for i, (l, s) in enumerate(zip(lums, sats)):
        if (colored and s <= chroma_cut) or abs(l - bg) > LUM_DELTA:
            mask[i] = 1

    cov = sum(mask) / len(mask)
    if cov < OCCUPANCY_MIN:
        return None, cov, bg, mask

    # modal colour of the masked pixels, quantised to 8 levels so small
    # anti-aliasing differences do not split the vote
    buckets: dict[tuple[int, int, int], int] = {}
    for (r, g, b), m in zip(samples, mask):
        if not m:
            continue
        key = (r >> 3, g >> 3, b >> 3)
        buckets[key] = buckets.get(key, 0) + 1
    if not buckets:
        return None, cov, bg, mask
    dom = max(buckets.items(), key=lambda kv: kv[1])[0]
    body_lum = 0.299 * (dom[0] * 8 + 4) + 0.587 * (dom[1] * 8 + 4) \
        + 0.114 * (dom[2] * 8 + 4)

    if body_lum > bg + COLOR_DELTA:
        color = "w"
    elif body_lum < bg - COLOR_DELTA:
        color = "b"
    else:
        # the body matches the square's brightness. decide by the outline: a
        # white piece carries a dark outline, a black piece a light one.
        piece_l = sorted(l for l, m in zip(lums, mask) if m)
        lo = max(1, len(piece_l) // 6)
        outline = piece_l[:lo] + piece_l[-lo:]
        o_lum = sum(outline) / len(outline)
        color = "w" if o_lum < bg else "b"
    return color, cov, bg, mask


def features(samples, bg: float, n: int = N):
    """signed luminance deltas normalised to [-1, 1].

    unlike a binary mask this keeps *how much* brighter/darker each pixel is,
    so a rook's crenellations or a bishop's mitre stay distinguishable, and a
    white piece reads as 'bright body + dark outline' on light and dark
    squares alike (only the magnitude changes, not the sign pattern).
    """
    deltas = [0.299 * r + 0.587 * g + 0.114 * b - bg for (r, g, b) in samples]
    peak = max((abs(d) for d in deltas), default=0.0)
    if peak <= 0:
        return [0.0] * (n * n)
    return [round(d / peak, 3) for d in deltas]


def cosine(a, b) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


def iou(a, b) -> float:
    inter = 0
    union = 0
    for x, y in zip(a, b):
        if x or y:
            union += 1
            if x and y:
                inter += 1
    return inter / union if union else 0.0


def classify(mask, feat, color: str, templates: dict, n: int = N):
    """-> (piece, score, margin).

    `mask` is the square's piece silhouette (see analyze_square) and `feat` its
    signed-luminance vector. Similarity is the IoU of the silhouette against
    the learned one: the silhouette is nearly identical for the same piece on a
    light and on a dark square (measured IoU 0.94), whereas the signed-luminance
    vector flips sign with the square colour and made a white pawn on a light
    square match nothing. `feat` stays as a tie-breaker for templates saved by
    older versions that only stored the cosine feature.

    margin = lead over the runner-up template. a small margin means the top
    template is not convincingly better (e.g. K vs Q on busy themes) and the
    square is treated as UNKNOWN instead of guessed — a wrong guess poisons
    the FEN, an unknown just gets carried from the previous read.
    """
    best = None
    best_score = -1.0
    second = -1.0
    # prefer shapes: keep the best silhouette match, and only consult `feat`
    # when no shape template exists at all.
    shape_best = None
    shape_score = -1.0
    shape_second = -1.0
    shape_count = 0
    for key, tpl in templates.items():
        if key[0] != color:
            continue
        if isinstance(tpl, dict):
            sil = tpl.get("mask")
            if sil and len(sil) == n * n:
                score = iou(mask, sil)
                shape_count += 1
                if score > shape_score:
                    shape_second = shape_score
                    shape_best = key[1]
                    shape_score = score
                elif score > shape_second:
                    shape_second = score
                continue
            vec = tpl.get("feat")
            if not vec or len(vec) != n * n:
                continue
            score = cosine(feat, vec)
        else:
            if len(tpl) != n * n:
                continue
            score = iou(mask, tpl)
        if score > best_score:
            second = best_score
            best = key[1]
            best_score = score
        elif score > second:
            second = score

    if shape_count:
        margin = shape_score - shape_second if shape_count > 1 else shape_score
        if shape_score < MATCH_MIN or margin < MIN_MARGIN:
            return None, shape_score, margin
        return shape_best, shape_score, margin

    if best is None:
        return None, 0.0, 0.0
    margin = best_score - second
    if best_score < MATCH_MIN or margin < MIN_MARGIN:
        return None, best_score, margin
    return best, best_score, margin


START_GRID = [
    "rnbqkbnr",
    "pppppppp",
    "........",
    "........",
    "........",
    "........",
    "PPPPPPPP",
    "RNBQKBNR",
]


def learn_templates(data: bytes, stride: int, rect: tuple[int, int, int, int],
                    flipped: bool = False, n: int = N, stats=None,
                    free_mode: bool = False) -> dict:
    """learn piece templates from a board on screen.

    When free_mode is False (default) it uses START_GRID to label each piece
    and requires the start position.

    When free_mode is True it ignores START_GRID and labels every occupied
    square as `free_<r>_<c>` so the caller can assign real labels afterwards.

    `stats` (optional dict) is filled with {"instances": {key: count}} so
    the log shows which piece types were learned from a single example.
    """
    ox, oy, w, h = rect
    sq_w = w / 8.0
    sq_h = h / 8.0
    acc: dict[str, list[list[int]]] = {}
    feats: dict[str, list[list[float]]] = {}

    for r in range(8):
        for c in range(8):
            if free_mode:
                key = f"free_{r}_{c}"
            else:
                src_r, src_c = (7 - r, 7 - c) if flipped else (r, c)
                ch = START_GRID[src_r][src_c]
                if ch == ".":
                    continue
                key = ("w" if ch.isupper() else "b") + ch.upper()
            samples = sample_square(data, stride, int(ox + c * sq_w),
                                    int(oy + r * sq_h), int(sq_w), int(sq_h), n)
            color, cov, bg, mask = analyze_square(samples, n)
            if cov < 0.10 or color is None:
                continue
            if not free_mode and color != key[0]:
                continue
            acc.setdefault(key, []).append(mask)
            feats.setdefault(key, []).append(features(samples, bg, n))
            if stats is not None:
                stats.setdefault("instances", {})
                stats["instances"][key] = stats["instances"].get(key, 0) + 1

    out = {}
    for key, masks in acc.items():
        feats_k = feats.get(key) or []
        out[key] = {
            # `mask` is what classification uses: a piece silhouette barely
            # changes between a light and a dark square, while the signed
            # luminance vector flips sign.
            "mask": [round(sum(m[i] for m in masks) / len(masks), 3)
                     for i in range(n * n)],
            "feat": ([round(sum(f[i] for f in feats_k) / len(feats_k), 4)
                      for i in range(n * n)] if feats_k else [0.0] * (n * n)),
        }
    return out


def read_grid(data: bytes, stride: int, rect: tuple[int, int, int, int],
              templates: dict, flipped: bool = False, n: int = N,
              prev=None, stats=None) -> tuple[list[list[str | None]], int]:
    """-> (grid in standard orientation, unknown count).

    `stats` (optional dict) is filled with per-square classification detail
    for debugging/tuning: {"squares": [{r, c, piece, score, margin}, ...]}.
    """
    ox, oy, w, h = rect
    sq_w = w / 8.0
    sq_h = h / 8.0
    raw: list[list[str | None]] = [[None] * 8 for _ in range(8)]
    unknown = 0
    doubt: list[tuple[int, int]] = []

    for r in range(8):
        for c in range(8):
            samples = sample_square(data, stride, int(ox + c * sq_w),
                                    int(oy + r * sq_h), int(sq_w), int(sq_h), n)
            color, cov, bg, mask = analyze_square(samples, n)
            if color is None:
                # no piece detected at all -> confidently empty square
                continue
            feat = features(samples, bg, n)
            piece, score, margin = classify(mask, feat, color, templates, n)
            if stats is not None:
                stats.setdefault("squares", []).append({
                    "r": r, "c": c, "piece": piece,
                    "score": round(score, 3), "margin": round(margin, 3),
                })
            if piece is None:
                unknown += 1
                # something IS on this square but we cannot name it. the FEN
                # will have a hole here, so remember it: a move whose path
                # crosses this square must not be suggested (the engine thinks
                # the square is empty and would route a piece straight through
                # the piece we failed to read).
                doubt.append((r, c))
                # only carry the previous piece over when the match was still
                # plausibly a piece; low-confidence ghosts (highlights, residue)
                # fade out instead of being cemented into the FEN.
                if prev is not None and score >= 0.30:
                    raw[r][c] = prev[r][c] if not flipped else prev[7 - r][7 - c]
                continue
            raw[r][c] = piece if color == "w" else piece.lower()

    if flipped:
        grid = [[raw[7 - r][7 - c] for c in range(8)] for r in range(8)]
        doubt = [(7 - r, 7 - c) for r, c in doubt]
    else:
        grid = raw
    if stats is not None:
        stats["doubt"] = doubt
    return grid, unknown


def grid_to_placement(grid) -> str:
    rows = []
    for r in range(8):
        s = ""
        empty = 0
        for c in range(8):
            p = grid[r][c]
            if not p:
                empty += 1
                continue
            if empty:
                s += str(empty)
                empty = 0
            s += p
        if empty:
            s += str(empty)
        rows.append(s)
    return "/".join(rows)


LIMITS = {"K": 1, "Q": 9, "R": 10, "B": 10, "N": 10, "P": 8}


def start_position_side(grid) -> str | None:
    """which side is at the BOTTOM of this grid, judging by the start position.

    -> "w" when white occupies rows 6-7 (white at the bottom: white's view)
    -> "b" when black occupies rows 6-7 (black at the bottom: black's view)
    -> None when the grid is not a start position at all.

    This is what `grid_ok` cannot answer: a mirrored start position is still a
    legal board (one king each, eight pawns, no pawn on the back rank), so
    `grid_ok` returns True for both orientations and `learn` used to keep
    whichever it tried first — `flipped=False`. With black, chess.com flips the
    board, so the app read the opponent's white pieces as its own and never
    recognised that it was black's turn.
    """
    if grid is None:
        return None
    bottom = [p for row in grid[6:8] for p in row if p]
    top = [p for row in grid[0:2] for p in row if p]
    if len(bottom) != 16 or len(top) != 16:
        return None
    bottom_white = sum(1 for p in bottom if p.isupper())
    top_white = sum(1 for p in top if p.isupper())
    # the start position has exactly one colour per end
    if bottom_white == 0 and top_white == 16:
        return "b"
    if bottom_white == 16 and top_white == 0:
        return "w"
    return None


def grid_ok(grid) -> bool:
    counts: dict[str, int] = {}
    for row in grid:
        for p in row:
            if p is None:
                continue
            counts[p] = counts.get(p, 0) + 1
    if counts.get("K", 0) != 1 or counts.get("k", 0) != 1:
        return False
    for piece, limit in LIMITS.items():
        for key in (piece, piece.lower()):
            if counts.get(key, 0) > limit:
                return False
    for c in range(8):
        if grid[0][c] in ("P", "p") or grid[7][c] in ("P", "p"):
            return False
    return True


def squares_changed(a, b) -> list[tuple[int, int]]:
    out = []
    for r in range(8):
        for c in range(8):
            if a[r][c] != b[r][c]:
                out.append((r, c))
    return out


def infer_turn(prev_grid, grid, prev_turn: str) -> str:
    """the side that just moved is the opposite of the side to move.

    every piece that appears on the new grid belongs to the side that moved:
    normal moves, captures (the mover's piece lands on the captured square)
    and promotions all add pieces of the mover's color. voting over the
    *gained* pieces avoids the tie a capture produces in a lost-square vote.
    """
    if prev_grid is None:
        return prev_turn
    gained_votes = {"w": 0, "b": 0}
    for r, c in squares_changed(prev_grid, grid):
        new = grid[r][c]
        if new:
            gained_votes["w" if new.isupper() else "b"] += 1
    if gained_votes["w"] == gained_votes["b"] == 0:
        return prev_turn
    if gained_votes["w"] > gained_votes["b"]:
        return "b"
    if gained_votes["b"] > gained_votes["w"]:
        return "w"
    return prev_turn


CASTLE_SQUARES = {
    "K": (7, 7), "Q": (7, 0),
    "k": (0, 7), "q": (0, 0),
}


def update_castling(rights: str, grid) -> str:
    kept = []
    for ch in rights:
        if ch in ("-", ""):
            continue
        if ch in ("K", "Q") and grid[7][4] != "K":
            continue
        if ch in ("k", "q") and grid[0][4] != "k":
            continue
        r, c = CASTLE_SQUARES[ch]
        rook = "R" if ch.isupper() else "r"
        if grid[r][c] != rook:
            continue
        kept.append(ch)
    return "".join(kept) or "-"


def find_move(prev_grid, grid) -> list[tuple[str, str]] | None:
    """return candidate (from, to) square pairs for the move between two grids."""
    if prev_grid is None:
        return None
    lost: list[tuple[int, int, str]] = []
    gained: list[tuple[int, int, str]] = []
    for r in range(8):
        for c in range(8):
            a, b = prev_grid[r][c], grid[r][c]
            if a == b:
                continue
            if a:
                lost.append((r, c, a))
            if b:
                gained.append((r, c, b))
    if not lost or not gained:
        return None

    def sq(rc):
        r, c = rc
        return f"{chr(97 + c)}{8 - r}"

    best = None
    best_d = 1e9
    for lr, lc, lp in lost:
        for gr, gc, gp in gained:
            if lp.upper() != gp.upper():
                continue
            d = (lr - gr) ** 2 + (lc - gc) ** 2
            if d < best_d:
                best_d = d
                best = ((lr, lc), (gr, gc))
    if not best:
        # fallback: promotion (pawn leaves, a piece appears on the last rank)
        for lr, lc, lp in lost:
            for gr, gc, gp in gained:
                if lp.upper() != "P":
                    continue
                if (lp == "P" and gr == 0 and lr == 1) or (
                    lp == "p" and gr == 7 and lr == 6
                ):
                    if abs(lc - gc) <= 1:
                        return [sq((lr, lc)), sq((gr, gc))]
        return None
    return [sq(best[0]), sq(best[1])]


def infer_ep(prev_grid, grid, turn_that_moved: str) -> str:
    """a double pawn push leaves an empty square behind it."""
    if prev_grid is None:
        return "-"
    pawn = "P" if turn_that_moved == "w" else "p"
    for r in range(8):
        for c in range(8):
            if grid[r][c] != pawn or prev_grid[r][c] == pawn:
                continue
            if turn_that_moved == "w" and r == 4 and prev_grid[6][c] == pawn:
                return f"{chr(97 + c)}3"
            if turn_that_moved == "b" and r == 3 and prev_grid[1][c] == pawn:
                return f"{chr(97 + c)}6"
    return "-"


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def load_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default
