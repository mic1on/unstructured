"""Isolated PDFium renderer: emit a verified image or a visible page-region crop."""

from __future__ import annotations

import io
import json
import math
import sys
from contextlib import closing
from ctypes import byref

import pypdfium2 as pdfium
from pypdfium2 import raw

from unstructured.partition.pdf_image.vlm_geometry import Box, coverage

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


def _covered_by_annotation(page: pdfium.PdfPage, box: Box) -> bool:
    """True when an annotation with a visible appearance overlaps the requested region."""
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        annot = raw.FPDFPage_GetAnnot(page, index)
        if not raw.FPDFAnnot_HasKey(annot, b"AP"):
            continue
        rect = raw.FS_RECTF()
        if raw.FPDFAnnot_GetRect(annot, byref(rect)) and _intersects(
            box, (rect.left, rect.bottom, rect.right, rect.top)
        ):
            return True
    return False


def _visible_regions(
    page: pdfium.PdfPage, box: Box, scan: bool, *, strict: bool
) -> list[tuple[float, Box]]:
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
        if obj.type != raw.FPDF_PAGEOBJ_IMAGE:
            if strict:
                return []
            continue
        if strict and not scan and not _matches(box, bounds):
            return []
        matrix = obj.get_matrix()
        if matrix.b or matrix.c or matrix.a == 0 or matrix.d == 0:
            return []
        if strict and not scan and (matrix.a < 0 or matrix.d < 0):
            return []
        active = raw.FPDF_BOOL()
        if not raw.FPDFPageObj_GetIsActive(obj, byref(active)) or not active.value:
            return []
        if strict and not scan:
            clip = raw.FPDFPageObj_GetClipPath(obj)
            if (
                (clip and raw.FPDFClipPath_CountPaths(clip) > 0)
                or raw.FPDFPageObj_HasTransparency(obj)
                or raw.FPDFPageObj_CountMarks(obj) != 0
            ):
                return []
        width, height = obj.get_px_size()
        span_x, span_y = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if min(width, height, span_x, span_y) <= 0 or (
            strict and not scan and width * height > MAX_PIXELS
        ):
            return []
        candidates.append((min(width / span_x, height / span_y), bounds))
    if scan:
        return candidates
    if strict:
        return candidates if len(candidates) == 1 else []
    return candidates


def render(
    data: bytes,
    index: int,
    box: Box,
    size: tuple[float, float],
    password: str | None,
    scan: bool,
    fallback: bool = False,
) -> bytes | None:
    with pdfium.PdfDocument(data, password=password) as document, closing(document[index]) as page:
        if scan:
            box = page.get_bbox()
        elif page.get_rotation() or not _matches(page.get_bbox(), (0, 0, *size)):
            return None
        if not fallback and _covered_by_annotation(page, box):
            return None
        images = _visible_regions(page, box, scan, strict=not fallback)
        if not images and not fallback:
            return None
        if scan and coverage([bounds for _, bounds in images], box) < 0.9:
            return None
        left, bottom, right, top = box
        width, height = right - left, top - bottom
        densities = [density for density, _ in images]
        scale = min(
            max(densities) if densities else 4.0,
            math.sqrt(MAX_PIXELS / (width * height)),
            8.0,
        )
        if max(width, height) * scale > 1_000_000:
            return None
        crop = (0, 0, 0, 0) if scan else (left, bottom, size[0] - right, size[1] - top)
        if min(crop) < 0:
            return None
        with closing(page.render(scale=scale, crop=crop, draw_annots=True)) as bitmap:
            output = io.BytesIO()
            bitmap.to_pil().convert("RGB").save(output, format="PNG")
            return output.getvalue()


def main() -> None:
    index, box, size, password, scan, fallback = json.loads(sys.stdin.buffer.readline())
    pixels = render(sys.stdin.buffer.read(), index, box, size, password, scan, fallback)
    if pixels:
        sys.stdout.buffer.write(pixels)


if __name__ == "__main__":
    main()
