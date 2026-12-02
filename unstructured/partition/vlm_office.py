"""Isolate the visible raster of a conventional OOXML picture, not its media part."""

from __future__ import annotations

import math
import zlib
from io import BytesIO
from typing import TYPE_CHECKING, Any

from PIL import Image

if TYPE_CHECKING:
    from unstructured.documents.elements import Element, ElementMetadata
    from unstructured.vlm.runtime import VLMRun


_DRAW = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_CROP = ("l", "t", "r", "b")
_MAX_PIXELS = 32_000_000


def _rectangular_picture(picture: Any, part: Any) -> Image.Image:
    namespace = picture.tag.rpartition("}")[0] + "}"
    properties = picture.find(namespace + "spPr")
    fill = picture.find(namespace + "blipFill")
    if properties is None or fill is None:
        raise ValueError("Missing picture definition")
    allowed_shape_tags = {_DRAW + "xfrm", _DRAW + "prstGeom"}
    allowed_fill_tags = {_DRAW + "blip", _DRAW + "srcRect", _DRAW + "stretch"}
    for definition in (picture, properties, fill):
        if len({child.tag for child in definition}) != len(definition):
            raise ValueError("Ambiguous picture geometry")
    if any(child.tag not in allowed_shape_tags for child in properties) or any(
        child.tag not in allowed_fill_tags for child in fill
    ):
        raise ValueError("Styled or tiled picture")
    geometry = properties.find(_DRAW + "prstGeom")
    transform = properties.find(_DRAW + "xfrm")
    if (
        geometry is None
        or geometry.get("prst") != "rect"
        or any(node.tag != _DRAW + "avLst" or len(node) for node in geometry)
        or transform is None
        or any(
            transform.get(attr) not in (None, "0", "false") for attr in ("rot", "flipH", "flipV")
        )
        or any(child.tag not in {_DRAW + "off", _DRAW + "ext"} for child in transform)
    ):
        raise ValueError("Unverified picture geometry")
    if any(node.get("hidden") not in (None, "0", "false") for node in picture.iter()):
        raise ValueError("Hidden picture")
    allowed_picture_tags = {namespace + tag for tag in ("nvPicPr", "blipFill", "spPr")}
    if any(child.tag not in allowed_picture_tags for child in picture):
        raise ValueError("Unsupported picture presentation")
    if any(
        node.tag in {namespace + "ph", _DRAW + "audioFile", _DRAW + "videoFile"}
        for node in picture.iter()
    ):
        raise ValueError("Placeholder or alternate media")
    blip = fill.find(_DRAW + "blip")
    stretch = fill.find(_DRAW + "stretch")
    if blip is None or stretch is None or set(blip.attrib) - {_REL + "embed", "cstate"}:
        raise ValueError("Linked or altered bitmap")
    if len(stretch) != 1 or stretch[0].tag != _DRAW + "fillRect" or stretch[0].attrib:
        raise ValueError("Transformed fill")
    if any(
        node.tag
        not in {
            _DRAW + "extLst",
            _DRAW + "ext",
            "{http://schemas.microsoft.com/office/drawing/2010/main}useLocalDpi",
        }
        for node in blip.iterdescendants()
    ):
        raise ValueError("Unsupported bitmap effect")
    relationship = part.rels[blip.attrib[_REL + "embed"]]
    if relationship.is_external or relationship.reltype != _REL[1:-1] + "/image":
        raise ValueError("Not an embedded picture")
    crop = fill.find(_DRAW + "srcRect")
    offsets = [int(crop.get(side, "0")) if crop is not None else 0 for side in _CROP]
    if any(value < 0 or value >= 100_000 for value in offsets):
        raise ValueError("Invalid crop")
    with Image.open(
        BytesIO(relationship.target_part.blob), formats=("PNG", "JPEG", "BMP", "GIF", "TIFF")
    ) as bitmap:
        if (
            bitmap.width * bitmap.height > _MAX_PIXELS
            or getattr(bitmap, "n_frames", 1) != 1
            or bitmap.getexif().get(274, 1) != 1
        ):
            raise ValueError("Unsupported raster geometry")
        left, top, right, bottom = (
            math.ceil(fraction * size / 100_000)
            for fraction, size in zip(offsets, (bitmap.width, bitmap.height) * 2)
        )
        if left + right >= bitmap.width or top + bottom >= bitmap.height:
            raise ValueError("No visible pixels")
        box = (left, top, bitmap.width - right, bitmap.height - bottom)
        visible = bitmap.crop(box).convert("RGBA")
        pixels = Image.new("RGB", visible.size, "white")
        pixels.paste(visible, mask=visible.getchannel("A"))
        return pixels


def recognize_picture(
    run: VLMRun, picture: Any, part: Any, metadata: ElementMetadata
) -> list[Element]:
    try:
        pixels = _rectangular_picture(picture, part)
    except (
        KeyError,
        ValueError,
        TypeError,
        OSError,
        SyntaxError,
        EOFError,
        zlib.error,
        Image.DecompressionBombError,
    ):
        return run.skipped(metadata)
    return run.image(pixels, metadata)
