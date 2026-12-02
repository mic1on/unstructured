"""Isolated PDFium renderer: emit only a verified image's final visible page pixels."""

from __future__ import annotations

import io
import json
import math
import sys
from contextlib import closing
from ctypes import byref

import pypdfium2 as pdfium
from pypdfium2 import raw

from unstructured.partition.pdf_image.vlm_geometry import Box, tiles_page

MAX_PIXELS = 12_000_000


def _matches(first: Box, second: Box) -> bool:
    return all(abs(left - right) <= 0.01 for left, right in zip(first, second, strict=True))


def _intersects(first: Box, second: Box) -> bool:
    return (
        first[0] < second[2]
        and first[2] > second[0]
        and first[1] < second[3]
        and first[3] > second[1]
    )


def _visible_regions(page: pdfium.PdfPage, box: Box, scan: bool) -> list[tuple[float, Box]]:
    candidates = []
    for obj in page.get_objects(max_depth=1):
        bounds = obj.get_bounds()
        if not all(math.isfinite(value) for value in bounds):
            return []
        if not _intersects(box, bounds):
            continue
        if (
            obj.type == raw.FPDF_PAGEOBJ_TEXT
            and raw.FPDFTextObj_GetTextRenderMode(obj) == raw.FPDF_TEXTRENDERMODE_INVISIBLE
        ):
            continue
        if obj.type != raw.FPDF_PAGEOBJ_IMAGE or (not scan and not _matches(box, bounds)):
            return []
        matrix = obj.get_matrix()
        if matrix.b or matrix.c or matrix.a <= 0 or matrix.d <= 0:
            return []
        if scan:
            clip = raw.FPDFPageObj_GetClipPath(obj)
            active = raw.FPDF_BOOL()
            if (
                not raw.FPDFPageObj_GetIsActive(obj, byref(active))
                or not active.value
                or (clip and raw.FPDFClipPath_CountPaths(clip) > 0)
                or raw.FPDFPageObj_HasTransparency(obj)
                or raw.FPDFPageObj_CountMarks(obj) != 0
            ):
                return []
        width, height = obj.get_px_size()
        span_x, span_y = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if min(width, height, span_x, span_y) <= 0 or width * height > MAX_PIXELS:
            return []
        candidates.append((min(width / span_x, height / span_y), bounds))
    return candidates if scan or len(candidates) == 1 else []


def render(
    data: bytes, index: int, box: Box, size: tuple[float, float], password: str | None, scan: bool
) -> bytes | None:
    with pdfium.PdfDocument(data, password=password) as document, closing(document[index]) as page:
        if (
            page.get_rotation()
            or not _matches(page.get_bbox(), (0, 0, *size))
            or raw.FPDFPage_GetAnnotCount(page) != 0
        ):
            return None
        images = _visible_regions(page, box, scan)
        if not images or (scan and not tiles_page([bounds for _, bounds in images], size)):
            return None
        left, bottom, right, top = box
        scale = min(
            max(density for density, _ in images),
            math.sqrt(MAX_PIXELS / ((right - left) * (top - bottom))),
            8.0,
        )
        if max(size) * scale > 1_000_000:
            return None
        crop = (left, bottom, size[0] - right, size[1] - top)
        if min(crop) < 0:
            return None
        with closing(page.render(scale=scale, crop=crop, draw_annots=True)) as bitmap:
            output = io.BytesIO()
            bitmap.to_pil().convert("RGB").save(output, format="PNG")
            return output.getvalue()


def main() -> None:
    index, box, size, password, scan = json.loads(sys.stdin.buffer.readline())
    pixels = render(sys.stdin.buffer.read(), index, box, size, password, scan)
    if pixels:
        sys.stdout.buffer.write(pixels)


if __name__ == "__main__":
    main()
