"""Conservative geometry shared by the PDF layout reader and isolated renderer."""

import math

Box = tuple[float, float, float, float]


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
