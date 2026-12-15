"""Merge visual recognition with native PDF elements before chunking."""

from __future__ import annotations

import io
import json
import math
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Iterable

from pdfminer.layout import LTChar, LTContainer, LTItem, LTPage, LTTextBox, LTTextLine
from PIL import Image as Bitmap
from PIL import ImageOps, UnidentifiedImageError

from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import (
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    Image,
    PageBreak,
)
from unstructured.errors import UnprocessableEntityError
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.pdf_image.pdfminer_utils import (
    PDFMinerConfig,
    extract_image_objects,
    open_pdfminer_pages_generator,
    rect_to_bbox,
)
from unstructured.partition.pdf_image.vlm_geometry import Box
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import SORT_MODE_BASIC, PartitionStrategy
from unstructured.partition.utils.sorting import sort_page_elements
from unstructured.telemetry import set_partition_strategy_used
from unstructured.vlm.runtime import VLM, VLMRun, resolve_vlm


def _descendants(node: LTItem) -> Iterable[LTItem]:
    yield node
    if isinstance(node, LTContainer):
        for child in node:
            yield from _descendants(child)


def _contains(outer: Box, inner: Box) -> bool:
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def _hidden_text_boxes(layout: LTPage) -> set[Box]:
    return {
        rect_to_bbox(item.bbox, layout.height)
        for item in _descendants(layout)
        if isinstance(item, (LTTextBox, LTTextLine))
        and (chars := [char for char in _descendants(item) if isinstance(char, LTChar)])
        and all(getattr(char, "rendermode", None) == 3 for char in chars)
    }


def _text_bounds(element: Element) -> Box | None:
    coords = element.metadata.coordinates
    return None if coords is None or not coords.points else (*coords.points[0], *coords.points[2])


def _render_region(
    data: bytes,
    number: int,
    box: Box,
    page_size: tuple[float, float],
    password: str | None,
    *,
    scan: bool,
    fallback: bool = False,
) -> Bitmap.Image | None:
    request = json.dumps([number, box, page_size, password, scan, fallback]).encode() + b"\n"
    with suppress(ValueError, OSError, subprocess.SubprocessError):
        result = subprocess.run(
            [sys.executable, "-m", "unstructured.partition.pdf_image.vlm_render"],
            input=request + data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout:
            with Bitmap.open(io.BytesIO(result.stdout)) as bitmap:
                return bitmap.convert("RGB")
    return None


@dataclass
class _Region:
    box: Box
    placeholder: Image
    fallback: list[Element] = field(default_factory=list)


def partition_with_vlm(
    filename: str | None,
    file: bytes | IO[bytes] | None,
    *,
    vlm: VLM | VLMRun | None,
    is_image: bool,
    strategy: str,
    last_modified: str | None,
    pdfminer_config: PDFMinerConfig,
    languages: list[str] | None,
    starting_page_number: int,
    include_page_breaks: bool,
    password: str | None,
) -> list[Element]:
    """Resolve the document run once, before reading any PDF or image bytes."""
    resolved, run = resolve_vlm(
        strategy,
        vlm,
        default_strategy=PartitionStrategy.HI_RES if is_image else PartitionStrategy.AUTO,
    )
    assert run is not None
    assert resolved is not None
    set_partition_strategy_used(resolved)
    return partition_visual(
        filename,
        file,
        is_image=is_image,
        strategy=resolved,
        run=run,
        metadata=ElementMetadata(filename=filename or None, last_modified=last_modified),
        pdfminer_config=pdfminer_config,
        languages=languages,
        starting_page_number=starting_page_number,
        include_page_breaks=include_page_breaks,
        password=password,
    )


def partition_visual(
    filename: str | None,
    file: bytes | IO[bytes] | None,
    *,
    is_image: bool,
    strategy: str,
    run: VLMRun,
    metadata: ElementMetadata,
    pdfminer_config: PDFMinerConfig,
    languages: list[str] | None,
    starting_page_number: int,
    include_page_breaks: bool,
    password: str | None,
) -> list[Element]:
    from unstructured.partition.pdf import PdfComplexity, _pdfminer_page_elements, pdf_complexity

    if filename:
        data = Path(filename).read_bytes()
    elif isinstance(file, bytes):
        data = file
    elif file is not None:
        data = file.read()
    else:
        raise ValueError("Supply a PDF or image file.")

    if strategy == "vlm":
        if is_image:
            media_type = (
                "image/png"
                if data.startswith(b"\x89PNG\r\n\x1a\n")
                else "image/jpeg"
                if data.startswith(b"\xff\xd8\xff")
                else None
            )
            if not media_type:
                raise UnsupportedFileFormatError(
                    "Whole-file VLM only supports PNG and JPEG images."
                )
        else:
            if b"%PDF-" not in data[:1024]:
                raise UnsupportedFileFormatError("Expected a PDF document.")
            media_type = "application/pdf"
        return run.document(
            data,
            media_type,
            metadata,
            starting_page_number=starting_page_number,
            include_page_breaks=include_page_breaks,
        )

    if is_image:
        metadata.page_number = starting_page_number
        if not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
            raise UnsupportedFileFormatError("Expected a PNG or JPEG image.")
        try:
            with Bitmap.open(io.BytesIO(data), formats=("PNG", "JPEG")) as image:
                if image.width * image.height > 32_000_000 or getattr(image, "n_frames", 1) != 1:
                    return run.skipped(metadata, "unsupported_image_geometry")
                visible = ImageOps.exif_transpose(image)
        except UnidentifiedImageError:
            return run.skipped(metadata, "invalid_image")
        except (Bitmap.DecompressionBombError, OSError, SyntaxError):
            return run.skipped(metadata, "invalid_image")
        with visible:
            return run.image(visible, metadata)

    if pdf_complexity(file=io.BytesIO(data)) is PdfComplexity.EXCEEDS_LIMITS:
        raise UnprocessableEntityError(
            "PDF content exceeds the decoding limits for image enrichment."
        )
    result = []
    pages = open_pdfminer_pages_generator(
        io.BytesIO(data), password=password, pdfminer_config=pdfminer_config
    )
    for index, (page, layout) in enumerate(pages):
        number = starting_page_number + index
        native = _pdfminer_page_elements(
            page,
            layout,
            number,
            filename or "",
            metadata.last_modified,
            languages,
            env_config.PDF_ANNOTATION_THRESHOLD,
        )
        pictures = extract_image_objects(layout)
        if not pictures:
            result.extend(sort_page_elements(sort_page_elements(native, SORT_MODE_BASIC)))
        else:
            dimensions = (layout.width, layout.height)
            space = PixelSpace(width=dimensions[0], height=dimensions[1])
            hidden = _hidden_text_boxes(layout)

            simple_page = (
                not page.rotate
                and tuple(page.cropbox) == tuple(page.mediabox)
                and tuple(page.mediabox[:2]) == (0, 0)
            )
            boxes = [picture.bbox for picture in pictures]
            scan_bitmap = None
            if all(_text_bounds(element) in hidden for element in native):
                scan_bitmap = _render_region(
                    data, index, (0, 0, *dimensions), dimensions, password, scan=True
                )
                if scan_bitmap is not None:
                    boxes = [(0, 0, *dimensions)]
            regions = []
            for box in boxes:
                left, top, right, bottom = rect_to_bbox(box, layout.height)
                points = ((left, top), (left, bottom), (right, bottom), (right, top))
                anchor = ElementMetadata(
                    filename=filename or None,
                    last_modified=metadata.last_modified,
                    page_number=number,
                    coordinates=CoordinatesMetadata(points=points, system=space),
                )
                regions.append(_Region(box, Image(text="", metadata=anchor)))

            entries: list[Element] = [region.placeholder for region in regions]
            for element in native:
                bounds = _text_bounds(element)
                owners = [
                    region
                    for region in regions
                    if bounds is not None
                    and bounds in hidden
                    and _contains(rect_to_bbox(region.box, layout.height), bounds)
                ]
                if len(owners) == 1:
                    owners[0].fallback.append(element)
                else:
                    entries.append(element)

            lookup = {id(region.placeholder): region for region in regions}
            for element in sort_page_elements(sort_page_elements(entries, SORT_MODE_BASIC)):
                region = lookup.get(id(element))
                if region is None:
                    result.append(element)
                    continue
                bitmap = scan_bitmap
                skipped_by_size = False
                if bitmap is None and all(math.isfinite(value) for value in region.box):
                    left, bottom, right, top = region.box
                    if run.below_visible_size_threshold(right - left, top - bottom):
                        blocks = run.skipped(element.metadata, "below_image_size_threshold")
                        skipped_by_size = True
                    elif simple_page and _contains((0, 0, *dimensions), region.box):
                        bitmap = _render_region(
                            data, index, region.box, dimensions, password, scan=False
                        )
                        if bitmap is None and run.allow_unverified:
                            bitmap = _render_region(
                                data,
                                index,
                                region.box,
                                dimensions,
                                password,
                                scan=False,
                                fallback=True,
                            )
                            if bitmap is not None:
                                element.metadata.vlm_source = {
                                    **(element.metadata.vlm_source or {}),
                                    "verified_region": False,
                                }
                if not skipped_by_size:
                    if bitmap is None:
                        blocks = run.skipped(element.metadata)
                    else:
                        with bitmap:
                            blocks = run.image(bitmap, element.metadata)
                result.extend(blocks)
                if not any(block.text.strip() for block in blocks):
                    result.extend(region.fallback)
        if include_page_breaks:
            result.append(PageBreak(text="", metadata=ElementMetadata(page_number=number)))
    return result
