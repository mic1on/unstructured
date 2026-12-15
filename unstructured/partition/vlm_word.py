"""Word picture occurrences in logical document order."""

from __future__ import annotations

import os
from copy import deepcopy
from functools import cached_property
from io import BytesIO
from typing import IO, TYPE_CHECKING, Any, Generator, Iterator

from docx.document import Document
from docx.oxml.ns import qn
from docx.parts.hdrftr import FooterPart, HeaderPart
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from unstructured.documents.elements import Element, ElementMetadata
from unstructured.partition.docx import _paragraph_text

if TYPE_CHECKING:
    from unstructured.partition.docx import DocxPartitionerOptions, _DocxPartitioner
    from unstructured.partition.vlm_word_render import RenderedWordPictures
    from unstructured.vlm.runtime import VLMRun

_PICTURES = "./w:r/w:drawing[.//pic:pic] | ./w:hyperlink/w:r/w:drawing[.//pic:pic]"
_OVERLAYS = (
    ".//wp:anchor | .//w:pict | .//w:object | .//w:framePr | .//w:tblpPr | .//w:txbxContent"
    " | .//*[local-name()='AlternateContent'] | .//w:altChunk"
)
_CLIPPING = (
    ".//w:spacing[@w:lineRule='exact'] | .//w:textDirection | .//w:position | .//w:vanish"
    " | .//w:webHidden | .//w:fitText | .//w:specVanish | .//w:tcFitText | .//w:bdr"
)


def visual_source(source: str | IO[bytes]) -> bytes:
    """Keep native extraction and lazy rendering on the exact same input snapshot."""
    limit = 32 * 1024**2
    if isinstance(source, (str, os.PathLike)):
        with open(source, "rb") as stream:
            data = stream.read(limit + 1)
    else:
        position = source.tell()
        try:
            source.seek(0)
            data = source.read(limit + 1)
        finally:
            source.seek(position)
    if len(data) > limit:
        raise ValueError("DOCX image enrichment supports files up to 32 MiB")
    return data


class WordPictures:
    """Picture locations and lazy layout/render state for one native Word traversal."""

    def __init__(self, opts: DocxPartitionerOptions, run: VLMRun):
        self._opts = opts
        self._run = run
        self._paragraph_number = 0
        self._table_number = 0

    def start_paragraph(self, paragraph: Paragraph) -> None:
        self._paragraph = paragraph
        self._paragraph_number += 1
        self._image_number = 0

    def fragment(
        self, item: Paragraph, label: str, partitioner: _DocxPartitioner
    ) -> Generator[Element, None, str]:
        """Consume the list label only once, even across drawings and rendered page breaks."""
        for piece in paragraph_parts(item):
            if isinstance(piece, Paragraph):
                yield from partitioner._classify_paragraph_to_element(piece, label)
                if _paragraph_text(piece).strip():
                    label = ""
            else:
                self._image_number += 1
                source = {"paragraph": self._paragraph_number, "image": self._image_number}
                yield from self._picture(piece, self._paragraph, source)
        return label

    def table(self, table: Table) -> Iterator[Element]:
        self._table_number += 1
        for paragraph, drawing, source in table_pictures(table, self._table_number):
            yield from self._picture(drawing, paragraph, source)

    @cached_property
    def _picture_limits(self) -> tuple[int, int] | None:
        return layout_limits(self._opts.document)

    @cached_property
    def _rendered_pictures(self) -> RenderedWordPictures:
        from unstructured.partition.vlm_word_render import RenderedWordPictures

        return RenderedWordPictures(self._opts.visual_source)

    def _picture(
        self, drawing: Any, paragraph: Paragraph, source: dict[str, Any]
    ) -> Iterator[Element]:
        from unstructured.partition.vlm_office import recognize_picture
        from unstructured.partition.vlm_word_render import picture_id

        run = self._run
        metadata = ElementMetadata(
            filename=self._opts.metadata_file_path,
            last_modified=self._opts.last_modified,
            page_number=self._opts.metadata_page_number,
        )
        metadata.vlm_source = source
        picture = inline_picture(drawing, paragraph, self._picture_limits)
        if picture is not None:
            blocks = recognize_picture(run, picture, paragraph.part, metadata)
            if not any(block.metadata.vlm_status == "unsafe" for block in blocks):
                yield from blocks
                return
        identifier = picture_id(drawing)
        if (
            not identifier
            or paragraph._p.xpath(
                ".//w:vanish | .//w:specVanish | .//w:webHidden"
                " | ancestor::w:del | ancestor::w:moveFrom"
            )
            or any(node.get("hidden") not in (None, "0", "false") for node in drawing.iter())
        ):
            yield from run.skipped(metadata, "hidden_or_unsupported_drawing")
            return
        rendered = self._rendered_pictures
        if identifier not in rendered.images:
            yield from run.skipped(metadata, rendered.reasons.get(identifier, rendered.reason))
            return
        from PIL import Image as Bitmap

        png, page = rendered.images[identifier]
        metadata.vlm_source = {**source, "rendered_page": page}
        with Bitmap.open(BytesIO(png)) as visible:
            yield from run.image(visible, metadata)


def _shell(element: Any, properties: str) -> Any:
    shell = element.makeelement(element.tag, attrib=element.attrib)
    if (props := element.find(qn(properties))) is not None:
        shell.append(deepcopy(props))
    return shell


def paragraph_parts(paragraph: Paragraph) -> Iterator[Paragraph | Any]:
    """Split only runs/hyperlinks that contain pictures; retain styles and link relationships."""
    source = paragraph._p
    drawings = set(source.xpath(_PICTURES))
    if not drawings:
        yield paragraph
        return
    fragment = _shell(source, "w:pPr")

    def pieces(node: Any) -> Iterator[Any]:
        if node in drawings:
            yield node
        elif node.tag not in (qn("w:r"), qn("w:hyperlink")):
            yield deepcopy(node)
        else:
            shell = _shell(node, "w:rPr")
            for child in node:
                if child.tag == qn("w:rPr"):
                    continue
                for piece in pieces(child):
                    if piece not in drawings:
                        shell.append(piece)
                    else:
                        yield shell
                        yield piece
                        shell = _shell(node, "w:rPr")
            yield shell

    for node in source:
        if node.tag == qn("w:pPr"):
            continue
        for piece in pieces(node):
            if piece not in drawings:
                fragment.append(piece)
            else:
                yield Paragraph(fragment, paragraph._parent)
                yield piece
                fragment = _shell(source, "w:pPr")
    yield Paragraph(fragment, paragraph._parent)


def layout_limits(document: Document) -> tuple[int, int] | None:
    """Without a Word layout engine, accept only conventional single-column, inline flow."""
    body = document.element.body
    if (
        body.xpath(_OVERLAYS)
        or body.xpath(".//w:cols[w:col or (@w:num and @w:num!='1')] | .//w:sectPr/w:textDirection")
        or document.styles.element.xpath(_OVERLAYS + " | " + _CLIPPING)
        or any(
            part.element.xpath(_OVERLAYS)
            for part in document.part.package.iter_parts()
            if isinstance(part, (HeaderPart, FooterPart))
        )
    ):
        return None
    widths, heights = [], []
    try:
        for section in document.sections:
            content_width = section.page_width - section.left_margin - section.right_margin
            widths.append(content_width - (section.gutter or 0))
            heights.append(section.page_height - section.top_margin - section.bottom_margin)
    except (ValueError, TypeError):
        return None
    return (min(widths), min(heights)) if widths and heights else None


def _twips(node: Any) -> int:
    if node.get(qn("w:type")) != "dxa":
        raise ValueError("Unresolved table dimension")
    value = int(node.attrib[qn("w:w")])
    if value < 0:
        raise ValueError("Negative table dimension")
    return value * 635


def _cell_width(cell: Any, parent_width: int, default_style: Any) -> int:
    """Bound a picture by the selected grid interval and its margins, in EMU."""
    row, table = cell.getparent(), cell.getparent().getparent()
    if row.tag != qn("w:tr") or table.tag != qn("w:tbl"):
        raise ValueError("Unknown table hierarchy")
    if table.xpath(
        "./w:tblPr/w:tblStyle | ./w:tblPr/w:bidiVisual | ./w:tblPr/w:tblCellSpacing"
        " | ./w:tr/w:tblPrEx/* | ./w:tr/w:trPr/w:tblCellSpacing"
    ):
        raise ValueError("Unresolved table layout")
    margins = {"left": 0, "right": 0}
    for properties in [default_style, table.tblPr]:
        if properties is None:
            continue
        for indent in properties.findall(qn("w:tblInd")):
            if _twips(indent) != 0:
                raise ValueError("Indented table")
        if properties.xpath("./w:jc[@w:val!='left' and @w:val!='start']"):
            raise ValueError("Unresolved table alignment")
    grid = [int(col.attrib[qn("w:w")]) * 635 for col in table.tblGrid.gridCol_lst]
    fixed = table.xpath("./w:tblPr/w:tblLayout[@w:type='fixed']")
    grid_outside = sum(grid) > parent_width and (fixed or len(grid) != 1)
    if not grid or any(width <= 0 for width in grid) or grid_outside:
        raise ValueError("Unresolved or out-of-bounds table grid")
    width_spec = table.tblPr.find(qn("w:tblW"))
    if (
        width_spec is not None
        and not (width_spec.get(qn("w:type")) == "auto" and width_spec.get(qn("w:w")) == "0")
        and (_twips(width_spec) != sum(grid) or sum(grid) > parent_width)
    ):
        raise ValueError("Table width does not match its grid")
    offset = row.grid_before
    selected_width = None
    for sibling in row.tc_lst:
        span = sibling.grid_span
        if offset < 0 or span <= 0 or offset + span > len(grid):
            raise ValueError("Cell lies outside its table grid")
        grid_width = sum(grid[offset : offset + span])
        if sibling.width != grid_width:
            raise ValueError("Ambiguous cell width")
        if sibling is cell:
            selected_width = min(grid_width, parent_width - sum(grid[:offset]))
        offset += span
    if selected_width is None or row.grid_after < 0 or offset + row.grid_after != len(grid):
        raise ValueError("Row width does not match table grid")
    for properties, tag in (
        (default_style, "w:tblCellMar"),
        (table.tblPr, "w:tblCellMar"),
        (cell.tcPr, "w:tcMar"),
    ):
        padding = properties.find(qn(tag)) if properties is not None else None
        if padding is None:
            continue
        for edge, name in (
            ("left", "left"),
            ("start", "left"),
            ("right", "right"),
            ("end", "right"),
        ):
            if (value := padding.find(qn("w:" + edge))) is not None:
                margins[name] = max(margins[name], _twips(value))
    return selected_width - sum(margins.values())


def inline_picture(
    drawing: Any, paragraph: Paragraph, limits: tuple[int, int] | None
) -> Any | None:
    if not limits or len(drawing) != 1 or drawing[0].tag != qn("wp:inline"):
        return None
    inline = drawing[0]
    graphic_data = inline.find(qn("a:graphic") + "/" + qn("a:graphicData"))
    extent = inline.find(qn("wp:extent"))
    if (
        graphic_data is None
        or len(graphic_data) != 1
        or graphic_data[0].tag != qn("pic:pic")
        or extent is None
        or any(node.get("hidden") not in (None, "0", "false") for node in inline.iter())
        or paragraph._p.xpath("./w:pPr/w:ind | " + _CLIPPING)
        or paragraph._p.xpath(
            "ancestor::w:tr/w:trPr/w:trHeight[@w:hRule='exact']"
            " | ancestor::w:tc/w:tcPr/w:textDirection"
        )
    ):
        return None
    try:
        width, height = int(extent.get("cx")), int(extent.get("cy"))
        max_width, max_height = limits
        cells = list(paragraph._p.iterancestors(qn("w:tc")))
        if cells:
            styles = paragraph.part.styles.element.xpath(
                "./w:style[@w:type='table' and (@w:default='1' or @w:default='true')]"
            )
            if len(styles) != 1 or styles[0].xpath("./w:basedOn | ./w:tblStylePr"):
                return None
            default_style = styles[0].find(qn("w:tblPr"))
            for cell in reversed(cells):
                max_width = _cell_width(cell, max_width, default_style)
        if width <= 0 or height <= 0 or width > max_width or height > max_height:
            return None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return graphic_data[0]


def table_pictures(
    table: Table, table_number: int, ancestors: tuple[dict[str, int], ...] = ()
) -> Iterator[tuple[Paragraph, Any, dict[str, Any]]]:
    for row_number, row in enumerate(table.rows, 1):
        column = row.grid_cols_before + 1
        for cell_xml in row._tr.tc_lst:
            position = {"table": table_number, "row": row_number, "column": column}
            column += max(cell_xml.grid_span, 1)
            if cell_xml.vMerge == "continue":
                continue
            path = (*ancestors, position)
            paragraph_number = nested_number = 0
            for block in _Cell(cell_xml, table).iter_inner_content():
                if isinstance(block, Table):
                    nested_number += 1
                    yield from table_pictures(block, nested_number, path)
                else:
                    paragraph_number += 1
                    for index, drawing in enumerate(block._p.xpath(_PICTURES), 1):
                        yield (
                            block,
                            drawing,
                            {
                                **position,
                                "cell_path": list(path),
                                "paragraph": paragraph_number,
                                "image": index,
                            },
                        )
