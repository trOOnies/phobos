"""Image analysis for the cleanup tool: black borders that can be cropped, blank shots,
screenshots taken across several monitors and screenshots of a social media post.

Results are cached per media item in ``media_analysis`` and keyed by the file's
SHA-256, so they stay valid until the content changes. Analysis works on a
downscaled copy (JPEG DCT draft + box filter), which is fast and averages out
compression noise along the borders.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from PIL import Image, ImageChops, ImageOps, ImageStat

from phobos import metadata as _metadata  # noqa: F401  (registers the HEIF opener)

VERSION = 3
WORK_SIZE = 1024  # long side of the analysed copy
DARK = 24  # luma at or below this counts as "black background"
MIN_TRIM = 0.08  # suggest a crop only when it removes at least 8% of the picture
MIN_KEEP = 0.05  # ... and leaves at least 5% of each dimension
BLANK_STDDEV = 6.0  # luma standard deviation below this is "almost a single colour"

Box = tuple[float, float, float, float]  # left, top, right, bottom as fractions

# Several screens. A screenshot of all monitors covers the bounding box of the desktop;
# when the monitors differ in size or aren't lined up, the space no monitor covers is
# filled with pure black. So: split the picture into strips of columns (or rows) whose
# non-black part has the same top and bottom; each wide strip is a screen. Monitors of
# the same size side by side leave no black, so a picture that is exactly N common
# screen shapes wide is also split, when there's a sharp seam at each split.
NO_SIGNAL = 6  # luma at or below this is the black nobody's monitor covers
SCREEN_ASPECTS = (16 / 9, 16 / 10, 4 / 3, 5 / 4, 3 / 2, 64 / 27, 43 / 18, 32 / 9, 256 / 135)
MIN_SCREEN_PX = (800, 600)  # smallest screen, in the original's pixels (either way round)
MIN_STRIP = 0.12  # a screen is at least this share of the picture's width (or height)
MAX_NOISE = 0.15  # ... and at most this share of it may be in no screen's strip
MIN_DEAD = 0.02  # at least this much of the picture is uncovered black
SEAM_STEP = 10  # a jump of more than this (in any channel) from one column to the next...
SEAM_ROWS = 0.5  # ... in at least this share of the rows is a seam between screens

# A post. A screenshot of a post (Instagram and the like) has the post's picture across the
# whole width of the screen, with the app around it: going down the screenshot, the colour
# changes suddenly and completely, in (nearly) every column at once, where the picture
# starts, and changes back to the app's colour where it ends. What is above, below or in
# the picture doesn't matter.
POST_STEP = 40  # a change of more than this (in any channel) between two rows...
POST_COLUMNS = 0.9  # ... in at least this share of the columns is an edge of the post
POST_SAME = 24  # just outside both edges, the colour differs by at most this...
POST_SAME_COLUMNS = 0.8  # ... in at least this share of the columns
POST_SHAPES = (0.5, 1.4)  # the post's height over its width (1.91:1 up to 3:4, roughly)


@dataclass
class Analysis:
    # Content box as fractions of the (orientation-corrected) picture, or None
    # when there is no black border worth cropping.
    crop: Box | None
    mean: float
    stddev: float
    # One box per monitor, left to right (or top to bottom), or None when it doesn't look
    # like a screenshot of several screens.
    screens: list[Box] | None = None
    # The picture of a post in a screenshot of it, or None.
    post: Box | None = None


def analyze_image(path: Path) -> Analysis:
    with Image.open(path) as im:
        size = im.size  # in the original's pixels, before draft() shrinks it
        im.draft("RGB", (WORK_SIZE, WORK_SIZE))
        drafted = im.size
        colour = ImageOps.exif_transpose(im).convert("RGB")
    if colour.size != drafted:  # turned upright
        size = size[::-1]
    colour.thumbnail((WORK_SIZE, WORK_SIZE), Image.Resampling.BOX)
    img = colour.convert("L")
    stat = ImageStat.Stat(img)
    mean, stddev = stat.mean[0], stat.stddev[0]

    w, h = img.size
    bbox = img.point(lambda v: 255 if v > DARK else 0).getbbox()
    crop = None
    if bbox is not None and stddev >= BLANK_STDDEV:
        left, top, right, bottom = bbox
        kept = (right - left) * (bottom - top) / (w * h)
        if (
            1 - kept >= MIN_TRIM
            and (right - left) >= w * MIN_KEEP
            and (bottom - top) >= h * MIN_KEEP
        ):
            crop = (left / w, top / h, right / w, bottom / h)
    screens = post = None
    if stddev >= BLANK_STDDEV:
        screens = find_screens(img, size, lambda: colour)
        post = find_post(colour)
        # Just a picture on a black background: that's for the black-border crop.
        if post and crop and all(abs(a - b) <= 0.01 for a, b in zip(post, crop, strict=True)):
            post = None
    return Analysis(
        crop=crop, mean=round(mean, 2), stddev=round(stddev, 2), screens=screens, post=post
    )


# --------------------------------------------------------------------------- a post


def find_post(img: Image.Image) -> Box | None:
    """The picture of a post in a screenshot of it, or None.

    ``img`` is the (downscaled) picture in colour. An edge is where (nearly) every column
    changes colour sharply from one row to the row after next (skipping the row a
    downscaled edge blurs into); the post lies between two edges with the same colour just
    outside both, and has the shape of a post.
    """
    w, h = img.size
    if h < 8 or w < 8:
        return None
    # For each row y: the share of columns where row y-1 and row y+1 differ sharply.
    jumps = _worst_channel(
        ImageChops.difference(img.crop((0, 2, w, h)), img.crop((0, 0, w, h - 2)))
    )
    jumps = jumps.point(lambda v: 255 if v > POST_STEP else 0)
    share = [v / 255 for v in jumps.resize((1, jumps.height), Image.Resampling.BOX).tobytes()]
    # Runs of rows that are all on the same edge: [first, last].
    edges: list[list[int]] = []
    for i, s in enumerate(share):
        y = i + 1
        if s < POST_COLUMNS:
            continue
        if edges and edges[-1][1] == y - 1:
            edges[-1][1] = y
        else:
            edges.append([y, y])

    # The biggest post-shaped band between two edges, with the same colour outside both.
    best: tuple[int, int] | None = None
    for i, (first, top) in enumerate(edges):
        above = first - 1
        for _, bottom in edges[i + 1 :]:
            below = bottom + 1
            if below >= h or not POST_SHAPES[0] <= (bottom - top) / w <= POST_SHAPES[1]:
                continue
            if best and bottom - top <= best[1] - best[0]:
                continue
            if _same_colour(img.crop((0, above, w, above + 1)), img.crop((0, below, w, below + 1))):
                best = (top, bottom)
    if best is None:
        return None
    return (0.0, best[0] / h, 1.0, best[1] / h)


def _worst_channel(diff: Image.Image) -> Image.Image:
    """The biggest of the three channels of a difference, pixel by pixel."""
    r, g, b = diff.split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b)


def _same_colour(a: Image.Image, b: Image.Image) -> bool:
    """Whether two rows of pixels are (mostly) the same colour, column by column."""
    same = _worst_channel(ImageChops.difference(a, b)).point(lambda v: 255 if v <= POST_SAME else 0)
    return ImageStat.Stat(same).mean[0] / 255 >= POST_SAME_COLUMNS


# --------------------------------------------------------------------------- several screens


def find_screens(
    img: Image.Image, size: tuple[int, int], colour: Callable[[], Image.Image]
) -> list[Box] | None:
    """The monitors in a screenshot of several screens, or None.

    ``img`` is the (downscaled, greyscale) picture; ``size`` its size in the original's
    pixels, which is what screen shapes and sizes are checked against. ``colour`` gives
    ``img`` in colour, for the few pictures where a seam between screens is looked for.
    """
    loaded: list[Image.Image] = []

    def coloured() -> Image.Image:
        if not loaded:
            loaded.append(colour())
        return loaded[0]

    found: list[Box] | None = None
    for across in (True, False):
        found = _strips(img if across else img.transpose(Image.Transpose.TRANSPOSE))
        if found is not None:
            found = found if across else [(t, left, b, r) for left, t, r, b in found]
            if all(_screen_like(s, size) for s in found):
                break
        found = None
    candidates = found or [(0.0, 0.0, 1.0, 1.0)]
    screens = [part for box in candidates for part in _split_equal(coloured, size, box)]
    return screens if len(screens) >= 2 else None


def _strips(img: Image.Image) -> list[Box] | None:
    """Screens side by side, told apart by the black where the desktop has no monitor."""
    w, h = img.size
    mask = img.point(lambda v: 255 if v > NO_SIGNAL else 0)
    spans = []
    for x in range(w):
        bbox = mask.crop((x, 0, x + 1, h)).getbbox()
        spans.append((bbox[1], bbox[3]) if bbox else (0, 0))

    # Runs of columns whose content starts and ends on the same rows.
    tol = max(2, round(h * 0.01))
    runs: list[list[int]] = []  # [first column, end column, top, bottom]
    for x, (top, bottom) in enumerate(spans):
        if runs and abs(top - runs[-1][2]) <= tol and abs(bottom - runs[-1][3]) <= tol:
            runs[-1][1] = x + 1
        else:
            runs.append([x, x + 1, top, bottom])
    wide = [r for r in runs if r[1] - r[0] >= w * MIN_STRIP]
    if len(wide) < 2 or sum(r[1] - r[0] for r in wide) < w * (1 - MAX_NOISE):
        return None
    # Neighbours that line up are one screen (or same-size screens, split later).
    merged = [list(wide[0])]
    for r in wide[1:]:
        last = merged[-1]
        if abs(r[2] - last[2]) <= tol and abs(r[3] - last[3]) <= tol:
            last[1] = r[1]
        else:
            merged.append(list(r))
    if len(merged) < 2:
        return None
    # Narrow runs between screens (blur at a seam) go to the screen on their left.
    for i, r in enumerate(merged):
        r[0] = 0 if i == 0 else merged[i - 1][1]
    merged[-1][1] = w

    dead = 0
    dark = 0.0  # sum of luma over the uncovered part
    for x0, x1, top, bottom in merged:
        if bottom - top < h * 0.25:
            return None
        for y0, y1 in ((0, top), (bottom, h)):
            if y1 > y0:
                dead += (x1 - x0) * (y1 - y0)
                dark += ImageStat.Stat(img.crop((x0, y0, x1, y1))).sum[0]
    # The uncovered part is solid black, not just a dark picture.
    if dead < w * h * MIN_DEAD or dark / dead > NO_SIGNAL / 2:
        return None
    return [(x0 / w, top / h, x1 / w, bottom / h) for x0, x1, top, bottom in merged]


def _pixels(box: Box, size: tuple[int, int]) -> tuple[float, float]:
    return (box[2] - box[0]) * size[0], (box[3] - box[1]) * size[1]


def _common_shape(w: float, h: float, tolerance: float) -> bool:
    ratio = max(w, h) / min(w, h)
    return any(abs(ratio - a) <= a * tolerance for a in SCREEN_ASPECTS)


def _screen_like(box: Box, size: tuple[int, int]) -> bool:
    w, h = _pixels(box, size)
    big = max(w, h) >= MIN_SCREEN_PX[0] and min(w, h) >= MIN_SCREEN_PX[1]
    return big and _common_shape(w, h, 0.03)


def _split_equal(colour: Callable[[], Image.Image], size: tuple[int, int], box: Box) -> list[Box]:
    """Same-size screens next to each other in ``box``, if it's exactly N screens long
    with a sharp seam at each split; else just ``box``."""
    w, h = _pixels(box, size)
    for across in (True, False):
        length, depth = (w, h) if across else (h, w)
        for n in (2, 3, 4):
            part = length / n
            big = part >= MIN_SCREEN_PX[0] and depth >= MIN_SCREEN_PX[1]
            if part < depth or not big or not _common_shape(part, depth, 0.015):
                continue
            left, top, right, bottom = box
            if across:
                step = (right - left) / n
                parts = [(left + i * step, top, left + (i + 1) * step, bottom) for i in range(n)]
            else:
                step = (bottom - top) / n
                parts = [(left, top + i * step, right, top + (i + 1) * step) for i in range(n)]
            img = colour()
            if all(_seam(img, a, b, across) for a, b in pairwise(parts)):
                return parts
    return [box]


def _seam(img: Image.Image, a: Box, b: Box, across: bool) -> bool:
    """Whether the picture changes sharply where screen ``a`` meets ``b``: windows,
    taskbars and wallpapers rarely carry on straight across."""
    w, h = img.size
    if not across:
        img = img.transpose(Image.Transpose.TRANSPOSE)
        w, h = h, w
        a, b = (a[1], a[0], a[3], a[2]), (b[1], b[0], b[3], b[2])
    y0, y1 = round(max(a[1], b[1]) * h), round(min(a[3], b[3]) * h)
    at = round(a[2] * w)
    reach = max(4, round(w * 0.05))
    x0, x1 = max(1, at - reach), min(w - 1, at + reach)
    if y1 - y0 < 4 or x1 - x0 < 8:
        return False
    region = img.crop((x0 - 1, y0, x1 + 1, y1))
    # For each column and the next one: the share of rows where any channel jumps.
    diff = ImageChops.difference(region.crop((1, 0, region.width, region.height)),
                                 region.crop((0, 0, region.width - 1, region.height)))  # fmt: skip
    jumps = ImageChops.lighter(ImageChops.lighter(*diff.split()[:2]), diff.split()[2])
    jumps = jumps.point(lambda v: 255 if v > SEAM_STEP else 0)
    share = [v / 255 for v in jumps.resize((jumps.width, 1), Image.Resampling.BOX).tobytes()]
    mid = at - (x0 - 1) - 1  # the step between columns at-1 and at
    edge = max(share[max(0, mid - 1) : mid + 2])
    rest = sorted(share[: max(0, mid - 2)] + share[mid + 3 :])
    typical = rest[len(rest) // 2] if rest else 0
    return edge >= SEAM_ROWS and edge >= 3 * typical
