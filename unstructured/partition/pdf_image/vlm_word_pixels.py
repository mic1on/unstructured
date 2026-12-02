"""Isolated PDFium worker for marker-tagged LibreOffice exports only."""

import json
import math
import re
import sys
from collections import Counter, defaultdict
from contextlib import closing
from ctypes import byref
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageChops
from pypdfium2 import raw

from unstructured.partition.pdf_image.vlm_render import MAX_PIXELS


def _locations(path, tokens):
    with pikepdf.open(path) as pdf:
        pages = {page.obj.objgen: index for index, page in enumerate(pdf.pages)}
        if len(pages) > 512 or "/StructTreeRoot" not in pdf.Root:
            return {}
        found = defaultdict(list)
        for obj in pdf.objects:
            if not isinstance(obj, pikepdf.Dictionary) or obj.get("/S") != pikepdf.Name.Figure:
                continue
            token = str(obj.get("/Alt", ""))
            if token not in tokens:
                continue
            children = obj.get("/K")
            mcid = (
                children[0]
                if isinstance(children, pikepdf.Array) and len(children) == 1
                else children
            )
            page = obj.get("/Pg")
            location = (
                (pages[page.objgen], mcid)
                if page is not None and page.objgen in pages and type(mcid) is int
                else None
            )
            found[token].append(location)
    unique = {
        token: values[0]
        for token, values in found.items()
        if len(values) == 1 and values[0] is not None
    }
    counts = Counter(unique.values())
    return {loc: token for token, loc in unique.items() if counts[loc] == 1}


def _render(page, scale, crop):
    with closing(page.render(scale=scale, crop=crop)) as bitmap:
        return bitmap.to_pil().convert("RGB")


def _visible_crop(page, objects, target):
    """Keep only pixels changed by this image that equal its isolated rendering on white."""
    width, height = page.get_size()
    left, bottom, right, top = target.get_bounds()
    if not all(map(math.isfinite, (left, bottom, right, top, width, height))):
        return None
    left, bottom, right, top = max(0, left), max(0, bottom), min(width, right), min(height, top)
    if left >= right or bottom >= top:
        return None
    pixels_w, pixels_h = target.get_px_size()
    if not 0 < pixels_w * pixels_h <= 32_000_000:
        return None
    scale = min(
        4.0,
        pixels_w / (right - left),
        pixels_h / (top - bottom),
        math.sqrt(MAX_PIXELS / ((right - left) * (top - bottom))),
    )
    if max(width, height) * scale > 65_536 or min(right - left, top - bottom) * scale < 2:
        return None
    crop = (left, bottom, width - right, height - top)
    final = _render(page, scale, crop)
    if not raw.FPDFPageObj_SetIsActive(target, False):
        return None
    try:
        without = _render(page, scale, crop)
    finally:
        if not raw.FPDFPageObj_SetIsActive(target, True):
            raise ValueError("Could not restore page")
    difference = ImageChops.difference(final, without)
    red, green, blue = difference.split()
    mask = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(lambda v: 255 if v else 0)
    if not mask.getbbox():
        return None
    hidden = []
    try:
        for obj in objects:
            if obj is not target:
                if not raw.FPDFPageObj_SetIsActive(obj, False):
                    return None
                hidden.append(obj)
        alone = _render(page, scale, crop)
    finally:
        for obj in hidden:
            if not raw.FPDFPageObj_SetIsActive(obj, True):
                raise ValueError("Could not restore page")
    red, green, blue = ImageChops.difference(final, alone).split()
    equal = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(
        lambda v: 0 if v else 255
    )
    mask = ImageChops.darker(mask, equal)
    if not mask.getbbox():
        return None
    return Image.composite(final, Image.new("RGB", final.size, "white"), mask)


def write_crops(directory, tokens):
    if len(tokens) > 512 or any(not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", token) for token in tokens):
        raise ValueError("Invalid local picture marker")
    path = directory / "input.pdf"
    locations = _locations(path, tokens)
    result = {}
    budget = 96 * 1024**2
    with pdfium.PdfDocument(path) as document:
        for index in sorted({page for page, _ in locations}):
            with closing(document[index]) as page:
                if (
                    page.get_rotation()
                    or raw.FPDFPage_GetAnnotCount(page)
                    or page.get_bbox() != (0, 0, *page.get_size())
                ):
                    continue
                objects = []
                for obj in page.get_objects(max_depth=1):
                    active = raw.FPDF_BOOL()
                    if not raw.FPDFPageObj_GetIsActive(obj, byref(active)):
                        raise ValueError("Unknown page object state")
                    if active.value:
                        objects.append(obj)
                groups = defaultdict(list)
                for obj in objects:
                    groups[raw.FPDFPageObj_GetMarkedContentID(obj)].append(obj)
                for mcid, group in groups.items():
                    token = locations.get((index, mcid))
                    if not token or len(group) != 1 or group[0].type != raw.FPDF_PAGEOBJ_IMAGE:
                        continue
                    image = _visible_crop(page, objects, group[0])
                    if image is None:
                        result[token] = "no_isolated_visible_pixels"
                        continue
                    output = directory / token
                    with image:
                        image.save(output, format="PNG")
                    budget -= output.stat().st_size
                    if budget < 0:
                        return result
                    result[token] = index + 1
    return result


if __name__ == "__main__":
    print(json.dumps(write_crops(Path(sys.argv[1]), set(json.load(sys.stdin)))))
