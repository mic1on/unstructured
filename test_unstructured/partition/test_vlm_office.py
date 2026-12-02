import shutil
from io import BytesIO

import docx
import pptx
import pytest
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image as Bitmap
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches

from unstructured.documents.elements import Image, Table
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.docx import partition_docx
from unstructured.partition.pptx import partition_pptx
from unstructured.partition.vlm_word_render import _offline_command
from unstructured.vlm import VLM, FileCache, VLMBlock


class RecordingProvider:
    identity = {"model": "office-fixture"}

    def __init__(self):
        self.images = []

    def recognize(self, request):
        assert request.scope == "image"
        with Bitmap.open(BytesIO(request.content)) as image:
            self.images.append(image.convert("RGB"))
        return [VLMBlock(kind="NarrativeText", text="read from picture")]


def bitmap():
    image = Bitmap.new("RGB", (32, 16), "blue")
    image.paste("red", (0, 0, 16, 16))
    stream = BytesIO()
    image.save(stream, "PNG")
    stream.seek(0)
    return stream


def office_file(document):
    stream = BytesIO()
    document.save(stream)
    stream.seek(0)
    return stream


def test_word_splits_one_run_around_picture_and_preserves_native_table_and_cell_paths():
    document = docx.Document()
    paragraph = document.add_paragraph(style="Caption")
    run = paragraph.add_run("Before")
    run.add_picture(bitmap())
    run.add_text("After")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Native cell"
    cell = table.cell(0, 1)
    cell.paragraphs[0].add_run().add_picture(bitmap())
    cell.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0].add_run().add_picture(bitmap())
    provider = RecordingProvider()

    elements = partition_docx(file=office_file(document), vlm=VLM(provider=provider))

    assert [element.text for element in elements] == [
        "Before",
        "read from picture",
        "After",
        "Native cell",
        "read from picture",
        "read from picture",
    ]
    assert isinstance(elements[3], Table)
    assert len(provider.images) == 1
    assert elements[1].metadata.page_number is None
    cell_image, nested_image = (element.metadata.vlm_source for element in elements[4:])
    assert (cell_image["table"], cell_image["row"], cell_image["column"]) == (1, 1, 2)
    assert len(nested_image["cell_path"]) == 2


def test_powerpoint_cropped_group_uses_slide_position_and_reuses_visible_pixels(tmp_path):
    presentation = pptx.Presentation()
    for _ in range(2):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(2), Inches(0.4)).text = "Before"
        group = slide.shapes.add_group_shape()
        picture = group.shapes.add_picture(bitmap(), Inches(1), Inches(1), Inches(2), Inches(1))
        picture.crop_left = 0.5
        group.left = Inches(3)
        group.top = Inches(2)
        native = slide.shapes.add_table(1, 1, 0, Inches(5), Inches(2), Inches(1))
        native.table.cell(0, 0).text = "Native table"
    provider = RecordingProvider()
    vision = VLM(provider=provider, cache=FileCache(tmp_path))

    elements = partition_pptx(file=office_file(presentation), vlm=vision, include_page_breaks=False)

    assert [element.text for element in elements] == [
        "Before",
        "read from picture",
        "Native table",
    ] * 2
    assert len(provider.images) == 1
    visible = provider.images[0]
    assert visible.size == (16, 16)
    assert visible.getextrema() == ((0, 0), (0, 0), (255, 255))
    assert [elements[index].metadata.page_number for index in (1, 4)] == [1, 2]
    assert elements[1].metadata.vlm_source["bbox_emu"] == [Inches(n) for n in (3, 2, 5, 3)]


@pytest.mark.parametrize("operation", ["overlay", "rotate", "external", "hidden", "nonrect"])
def test_powerpoint_uncertain_pixels_never_reach_provider(operation):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    picture = slide.shapes.add_picture(bitmap(), 0, 0, Inches(2), Inches(1))
    if operation == "overlay":
        slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(1), 0, Inches(1), Inches(1))
    elif operation == "rotate":
        picture.rotation = 25
    elif operation == "external":
        picture._element.xpath("./p:blipFill/a:blip")[0].set(qn("r:link"), "external-id")
    elif operation == "hidden":
        picture._element.xpath("./p:nvPicPr/p:cNvPr")[0].set("hidden", "1")
    else:
        picture._element.xpath("./p:spPr/a:prstGeom")[0].set("prst", "ellipse")
    provider = RecordingProvider()

    elements = partition_pptx(file=office_file(presentation), vlm=VLM(provider=provider))

    assert not provider.images
    assert any(isinstance(element, Image) for element in elements)


@pytest.mark.parametrize(
    ("paint_after", "content", "clipped_axes", "expected_calls"),
    [
        (True, "text", (), 0),
        (True, "text", ("vertOverflow",), 0),
        (True, "text", ("horzOverflow",), 0),
        (True, "text", ("vertOverflow", "horzOverflow"), 1),
        (False, "text", (), 1),
        (True, "", (), 1),
    ],
)
def test_powerpoint_text_overflow_is_not_bounded_by_the_nominal_frame(
    paint_after, content, clipped_axes, expected_calls
):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    def textbox():
        shape = slide.shapes.add_textbox(0, Inches(1), Inches(0.1), Inches(0.1))
        shape.text = content * 80
        properties = shape.element.xpath("./p:txBody/a:bodyPr")[0]
        properties.remove(properties.xpath("./a:spAutoFit")[0])
        for axis in clipped_axes:
            properties.set(axis, "clip")

    if not paint_after:
        textbox()
    slide.shapes.add_picture(bitmap(), Inches(2), Inches(1), Inches(2), Inches(1))
    if paint_after:
        textbox()
    provider = RecordingProvider()

    elements = partition_pptx(file=office_file(presentation), vlm=VLM(provider=provider))

    assert len(provider.images) == expected_calls
    assert (expected_calls == 0) == any(
        isinstance(element, Image) and element.metadata.vlm_status == "unsafe"
        for element in elements
    )


@pytest.mark.parametrize(
    "layout", ["indent", "unknown-indent", "grid-outside", "cell-margin", "span-outside"]
)
def test_word_uncertain_table_offsets_without_renderer_never_upload(layout, monkeypatch):
    monkeypatch.setattr(
        "unstructured.partition.vlm_word_render._offline_command", lambda work: None
    )
    document = docx.Document()
    table = document.add_table(1, 2)
    table.autofit = False
    cell = table.cell(0, 1)
    cell.paragraphs[0].add_run().add_picture(bitmap(), width=Inches(1))
    if layout in ("indent", "unknown-indent"):
        indent = OxmlElement("w:tblInd")
        indent.set(qn("w:type"), "dxa" if layout == "indent" else "auto")
        indent.set(qn("w:w"), "12500" if layout == "indent" else "0")
        table._tbl.tblPr.append(indent)
    elif layout == "grid-outside":
        table.columns[0].width = Inches(9)
    elif layout == "span-outside":
        cell._tc.grid_span = 2
    else:
        margins = OxmlElement("w:tcMar")
        left = OxmlElement("w:left")
        left.set(qn("w:type"), "dxa")
        left.set(qn("w:w"), "4000")
        margins.append(left)
        cell._tc.tcPr.append(margins)
    provider = RecordingProvider()

    elements = partition_docx(file=office_file(document), vlm=VLM(provider=provider))

    assert not provider.images
    assert [type(element) for element in elements] == [Table, Image]
    assert elements[1].metadata.vlm_status == "unsafe"
    assert elements[1].metadata.vlm_source["skip_reason"] == "offline_renderer_unavailable"


def test_word_oversized_table_is_rendered_in_place_without_reflow(tmp_path):
    if not shutil.which("soffice") or not _offline_command(tmp_path):
        pytest.skip("offline LibreOffice renderer not installed")
    document = docx.Document()
    table = document.add_table(1, 2)
    table.autofit = False
    table.columns[0].width = Inches(4)
    table.columns[1].width = Inches(6)
    table.cell(0, 0).width = Inches(4.5)
    table.cell(0, 1).width = Inches(4.5)
    table.cell(0, 1).paragraphs[0].add_run().add_picture(bitmap(), width=Inches(1))
    provider = RecordingProvider()

    stream = office_file(document)
    original = stream.getvalue()
    elements = partition_docx(file=stream, vlm=VLM(provider=provider))

    assert len(provider.images) == 1
    assert elements[1].metadata.vlm_source["column"] == 2
    assert elements[1].metadata.vlm_source["rendered_page"] == 1
    assert stream.getvalue() == original


def test_fixed_word_table_with_provable_width_keeps_cell_image():
    document = docx.Document()
    table = document.add_table(1, 2)
    table.autofit = False
    table.cell(0, 1).paragraphs[0].add_run().add_picture(bitmap(), width=Inches(1))
    provider = RecordingProvider()

    elements = partition_docx(file=office_file(document), vlm=VLM(provider=provider))

    assert len(provider.images) == 1
    assert elements[1].metadata.vlm_source["column"] == 2


def test_word_does_not_upload_an_exactly_clipped_row_or_a_hidden_run():
    document = docx.Document()
    paragraph = document.add_paragraph()
    run = paragraph.add_run()
    run.font.hidden = True
    run.add_picture(bitmap())
    table = document.add_table(1, 1)
    height = OxmlElement("w:trHeight")
    height.set(qn("w:hRule"), "exact")
    height.set(qn("w:val"), "1")
    table.rows[0]._tr.get_or_add_trPr().append(height)
    table.cell(0, 0).paragraphs[0].add_run().add_picture(bitmap())
    provider = RecordingProvider()

    elements = partition_docx(file=office_file(document), vlm=VLM(provider=provider))

    assert not provider.images
    assert len([element for element in elements if isinstance(element, Image)]) == 2


@pytest.mark.parametrize("partitioner", [partition_docx, partition_pptx])
def test_direct_office_whole_document_strategy_is_rejected(partitioner):
    provider = RecordingProvider()
    with pytest.raises(UnsupportedFileFormatError):
        partitioner(file=BytesIO(b"must not be sent"), strategy="vlm", vlm=VLM(provider=provider))
    assert not provider.images


@pytest.mark.parametrize("failed", [False, True])
def test_word_empty_or_failed_recognition_keeps_body_in_reading_order(failed):
    class NoText:
        identity = {"model": "no-text"}

        def recognize(self, request):
            if failed:
                raise TimeoutError("deadline reached")
            return []

    document = docx.Document()
    paragraph = document.add_paragraph(style="Caption")
    paragraph.add_run("Before")
    paragraph.add_run().add_picture(bitmap())
    paragraph.add_run("After")

    elements = partition_docx(file=office_file(document), vlm=VLM(provider=NoText()))

    assert [element.text for element in elements] == ["Before", "", "After"]
    assert isinstance(elements[1], Image)
    assert elements[1].metadata.vlm_status == ("failed" if failed else "no_content")


def test_visible_crop_is_shared_between_word_and_slides_but_locations_are_not(tmp_path):
    from unstructured.partition.auto import partition

    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    shape = slide.shapes.add_picture(bitmap(), Inches(1), Inches(1))
    shape.crop_right = 0.5
    slides = tmp_path / "sample.pptx"
    presentation.save(slides)
    document = docx.Document()
    drawing = document.add_paragraph().add_run().add_picture(bitmap())
    part_fill = drawing._inline.xpath(".//pic:blipFill")[0]
    crop = OxmlElement("a:srcRect")
    crop.set("r", "50000")
    part_fill.insert(1, crop)
    word = tmp_path / "sample.docx"
    document.save(word)
    provider = RecordingProvider()
    vision = VLM(provider=provider, cache=FileCache(tmp_path / "cache"))

    slide_items = partition(filename=str(slides), vlm=vision, starting_page_number=4)
    word_items = partition(filename=str(word), vlm=vision)

    assert len(provider.images) == 1
    assert provider.images[0].getextrema() == ((255, 255), (0, 0), (0, 0))
    assert [element.text for element in word_items] == ["read from picture"]
    assert slide_items[0].metadata.vlm_source["slide"] == 4
    assert word_items[0].metadata.vlm_source == {"paragraph": 1, "image": 1}
    assert word_items[0].metadata.page_number is None
