"""Conservative, bounded checks for an individual animation cel."""

from itertools import groupby
from statistics import median

from PIL import Image, ImageChops, ImageStat

LIGHT = bytes(int(value >= 228) for value in range(256))
DARK = bytes(int(value <= 27) for value in range(256))


def _gutters(gray: Image.Image) -> list[tuple[int, int]]:
    # Search for nearly solid light/dark strips spanning the image. Keep outer
    # margins separate: plain sky or a wall is not an interior divider.
    width, height = gray.size
    pixels = gray.tobytes()
    rows = []
    for y in range(height):
        row = pixels[y * width : (y + 1) * width]
        if max(row.translate(LIGHT).count(1), row.translate(DARK).count(1)) >= width * 0.96:
            rows.append(y)
    bands = []
    for _, group in groupby(enumerate(rows), lambda pair: pair[1] - pair[0]):
        ys = [row for _, row in group]
        if len(ys) >= 2:
            bands.append((ys[0], ys[-1] + 1))
    return bands


def _split(gray: Image.Image) -> tuple[list[tuple[int, int]], bool]:
    bands = _gutters(gray)
    height = gray.height
    start = bands[0][1] if bands and bands[0][0] == 0 else 0
    end = bands[-1][0] if bands and bands[-1][1] == height else height
    border = min(start, height - end) >= height * 0.18 and end > start
    parts = []
    for low, high in bands:
        if low <= start or high >= end or high - low > height * 0.06:
            continue
        parts.append((start, low))
        start = high
    parts.append((start, end))
    sizes = [b - a for a, b in parts]
    if not 2 <= len(parts) <= 10 or min(sizes) < max(12, max(sizes) * 0.72):
        return [], border
    return parts, border


def _repeated(gray: Image.Image, parts: list[tuple[int, int]]) -> bool:
    if not parts:
        return False
    panels = [gray.crop((0, a, gray.width, b)).resize((40, 24)) for a, b in parts]
    contrast = median(ImageStat.Stat(panel).stddev[0] for panel in panels)
    # A continuous horizon behind a window repeats along one axis only.
    cross_detail = median(
        ImageStat.Stat(panel.crop((2, 2, 38, 22)).resize((1, 20))).stddev[0] for panel in panels
    )
    if contrast < 10 or cross_detail < 3:
        return False
    changes = [
        ImageStat.Stat(ImageChops.difference(left, right)).mean[0]
        for left, right in zip(panels, panels[1:], strict=False)
    ]
    return median(changes) < min(22, contrast * 0.55)


def frame_defect(image: Image.Image, expected: tuple[int, int] | None = None) -> str | None:
    if expected:
        width, height = expected
        # Compare against the negotiated provider size, including fixed square outputs.
        aspect = image.width * height / (image.height * width)
        if not 0.78 <= aspect <= 1.28:
            return "ASPECT"
    small = image.convert("RGB")
    small.thumbnail((640, 640))
    if max(ImageStat.Stat(small).stddev) < 2.0:
        return "FLAT"
    gray = small.convert("L")
    transposed = gray.transpose(Image.Transpose.TRANSPOSE)
    rows, vertical_border = _split(gray)
    cols, horizontal_border = _split(transposed)
    if _repeated(gray, rows) or _repeated(transposed, cols):
        return "PANELS"
    if rows and cols:
        # Independent, detailed tiles separated by a regular grid. A plain
        # window with empty panes does not provide this evidence.
        tiles = [
            gray.crop((x, y, right, bottom)).resize((24, 24))
            for x, right in cols
            for y, bottom in rows
        ]
        if all(ImageStat.Stat(tile).stddev[0] > 14 for tile in tiles):
            return "PANELS"
    if vertical_border or horizontal_border:
        return "BORDER"
    return None
