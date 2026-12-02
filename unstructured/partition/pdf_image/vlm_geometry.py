"""Conservative geometry shared by the PDF layout reader and isolated renderer."""

import math

Box = tuple[float, float, float, float]


def coverage(boxes: list[Box], area: Box, *, resolution: int = 200) -> float:
    """Fraction of `area` covered by the union of `boxes`, clipped to the area."""
    left, bottom, right, top = area
    width, height = right - left, top - bottom
    if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
        return 0.0
    clipped = [
        (max(left, x0), max(bottom, y0), min(right, x1), min(top, y1))
        for x0, y0, x1, y1 in boxes
        if max(left, x0) < min(right, x1) and max(bottom, y0) < min(top, y1)
    ]
    if not clipped:
        return 0.0
    step = max(width, height) / resolution
    columns, rows = math.ceil(width / step), math.ceil(height / step)
    grid = bytearray(columns * rows)
    for x0, y0, x1, y1 in clipped:
        for column in range(int((x0 - left) / step), min(columns, math.ceil((x1 - left) / step))):
            start = column * rows
            for row in range(int((y0 - bottom) / step), min(rows, math.ceil((y1 - bottom) / step))):
                grid[start + row] = 1
    return sum(grid) / len(grid)


def tiles_page(boxes: list[Box], size: tuple[float, float]) -> bool:
    """True only for a non-overlapping, edge-to-edge rectangular dissection of the page."""
    if len(boxes) < 2:
        return False
    width, height = size
    if not all(math.isfinite(value) and value > 0 for value in size):
        return False
    corners: set[tuple[float, float]] = set()
    areas = []
    for left, bottom, right, top in boxes:
        if not (0 <= left < right <= width and 0 <= bottom < top <= height):
            return False
        corners.symmetric_difference_update(
            ((left, bottom), (left, top), (right, bottom), (right, top))
        )
        areas.append((right - left) * (top - bottom))
    return corners == {(0, 0), (0, height), (width, 0), (width, height)} and math.isclose(
        math.fsum(areas), width * height, rel_tol=1e-12, abs_tol=0
    )
