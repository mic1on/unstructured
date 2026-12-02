from io import BytesIO
from zipfile import ZipFile

import docx
import pikepdf
import pytest
from docx.oxml.ns import qn
from lxml import etree
from PIL import Image

from unstructured.partition.pdf_image.vlm_word_pixels import write_crops
from unstructured.partition.vlm_word_render import _tagged_copy


def tagged_pdf(path, operations, duplicate=False):
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(120, 100))
        bitmap = Image.new("RGB", (60, 20), "red")
        bitmap.paste("blue", (30, 0, 60, 20))
        resource = pdf.make_stream(
            bitmap.tobytes(),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=60,
            Height=20,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Name.DeviceRGB,
        )
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Picture=resource))
        page.Contents = pdf.make_stream(operations.encode())
        figure = pikepdf.Dictionary(
            Type=pikepdf.Name.StructElem,
            S=pikepdf.Name.Figure,
            Pg=page.obj,
            K=pikepdf.Array([2]),
            Alt="fixture",
        )
        figures = [pdf.make_indirect(figure)]
        if duplicate:
            figures.append(pdf.make_indirect(pikepdf.Dictionary(figure)))
        pdf.Root.StructTreeRoot = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot, K=pikepdf.Array(figures))
        )
        for item in figures:
            item.P = pdf.Root.StructTreeRoot
        pdf.save(path)


@pytest.mark.parametrize("visibility", ["clip", "overlay", "occluded", "ambiguous"])
def test_only_the_tagged_figures_final_visible_pixels_can_leave_the_page(tmp_path, visibility):
    prefix = "50 10 30 20 re W n " if visibility == "clip" else ""
    width = 60 if visibility == "occluded" else 30
    overlay = f"0 1 0 rg 20 10 {width} 20 re f" if visibility in ("overlay", "occluded") else ""
    tagged_pdf(
        tmp_path / "input.pdf",
        f"/Figure <</MCID 2>> BDC q {prefix}60 0 0 20 20 10 cm /Picture Do Q EMC\n{overlay}",
        visibility == "ambiguous",
    )
    result = write_crops(tmp_path, {"fixture"})
    if visibility in ("occluded", "ambiguous"):
        assert not (tmp_path / "fixture").exists()
        assert result.get("fixture") in (None, "no_isolated_visible_pixels")
        return
    assert result == {"fixture": 1}
    with Image.open(tmp_path / "fixture") as image:
        assert image.size == (60, 20)
        assert set(image.getdata()) == {(0, 0, 255), (255, 255, 255)}


def test_copy_does_not_drop_overlays_or_duplicate_occurrence_ids(tmp_path):
    document = docx.Document()
    for _ in range(3):
        blob = BytesIO()
        Image.new("RGB", (24, 16), "navy").save(blob, "PNG")
        document.add_paragraph().add_run().add_picture(BytesIO(blob.getvalue()))
    props = document.element.body.xpath(".//wp:docPr")
    props[2].set("id", props[1].get("id"))
    data = BytesIO()
    document.save(data)
    destination = tmp_path / "tagged.docx"
    tokens = _tagged_copy(data.getvalue(), destination)
    assert list(tokens.values()) == [props[0].get("id")]
    with ZipFile(data) as original, ZipFile(destination) as tagged:
        assert set(original.namelist()) == set(tagged.namelist())
        for name in original.namelist():
            if name != "word/document.xml":
                assert tagged.read(name) == original.read(name)
        root = etree.fromstring(tagged.read("word/document.xml"))
        tagged_property = next(root.iter(qn("wp:docPr")))
        assert tagged_property.attrib.pop("descr") in tokens
        assert etree.tostring(root) == etree.tostring(
            etree.fromstring(original.read("word/document.xml"))
        )


def test_external_picture_never_enters_local_office_renderer(tmp_path):
    from docx.opc.constants import RELATIONSHIP_TYPE

    document = docx.Document()
    document.part.relate_to(
        "https://example.invalid/picture.png", RELATIONSHIP_TYPE.IMAGE, is_external=True
    )
    data = BytesIO()
    document.save(data)
    with pytest.raises(ValueError):
        _tagged_copy(data.getvalue(), tmp_path / "not-rendered.docx")
