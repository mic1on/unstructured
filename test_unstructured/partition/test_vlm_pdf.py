import io

import pytest
from PIL import Image as PILImage
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from unstructured.documents.elements import Image, PageBreak
from unstructured.partition.auto import partition
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.image import partition_image
from unstructured.partition.pdf import partition_pdf
from unstructured.vlm import VLM, FileCache, VLMBlock


class RecordingProvider:
    identity = {"provider": "fixture", "model": "1"}

    def __init__(self, fail=False):
        self.requests = []
        self.fail = fail

    def recognize(self, request):
        self.requests.append(request)
        if self.fail:
            raise TimeoutError
        return [VLMBlock(text=f"Recognized {len(self.requests)}", kind="NarrativeText")]


def _image(size=(30, 20)):
    image = PILImage.new("RGB", size, "navy")
    image.paste("red", (0, 0, size[0] // 2, size[1]))
    return image


def _pdf(pages):
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject(key): NameObject(value)
            for key, value in {
                "/Type": "/Font",
                "/Subtype": "/Type1",
                "/BaseFont": "/Helvetica",
            }.items()
        }
    )
    for content, image in pages:
        page = writer.add_blank_page(240, 320)
        resources = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F"): font})}
        )
        if image is not None:
            pictures = image if isinstance(image, dict) else {"/Img": image}
            xobjects = DictionaryObject()
            for name, picture in pictures.items():
                graphic = DecodedStreamObject()
                graphic.update(
                    {
                        NameObject(key): NameObject(value)
                        for key, value in {
                            "/Type": "/XObject",
                            "/Subtype": "/Image",
                            "/ColorSpace": "/DeviceRGB",
                        }.items()
                    }
                )
                for key, value in (
                    ("/Width", picture.width),
                    ("/Height", picture.height),
                    ("/BitsPerComponent", 8),
                ):
                    graphic[NameObject(key)] = NumberObject(value)
                graphic.set_data(picture.tobytes())
                xobjects[NameObject(name)] = writer._add_object(graphic)
            resources[NameObject("/XObject")] = xobjects
        page[NameObject("/Resources")] = resources
        stream = DecodedStreamObject()
        stream.set_data(content.encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    target = io.BytesIO()
    writer.write(target)
    return target.getvalue()


def _text(text, height, *, hidden=False):
    return f"BT /F 12 Tf {3 if hidden else 0} Tr 12 {height} Td ({text}) Tj ET\n"


def test_mixed_pdf_sends_only_the_two_visible_images_at_their_positions():
    picture = _image()
    scan = _image((240, 320))
    data = _pdf(
        [
            (_text("First", 300), None),
            (
                _text("Before", 300) + "q 60 0 0 40 12 160 cm /Img Do Q\n" + _text("After", 32),
                picture,
            ),
            ("q 240 0 0 320 0 0 cm /Img Do Q\n" + _text("Old OCR", 110, hidden=True), scan),
        ]
    )
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider), starting_page_number=8)

    assert [(el.metadata.page_number, el.text) for el in elements] == [
        (8, "First"),
        (9, "Before"),
        (9, "Recognized 1"),
        (9, "After"),
        (10, "Recognized 2"),
    ]
    assert [request.scope for request in provider.requests] == ["image", "image"]
    for expected, request in zip((picture, scan), provider.requests, strict=True):
        with PILImage.open(io.BytesIO(request.content)) as actual:
            assert actual.size == expected.size
            assert actual.convert("RGB").tobytes() == expected.tobytes()
    assert elements[2].metadata.coordinates.points == ((12, 120), (12, 160), (72, 160), (72, 120))

    provider.requests.clear()
    partition_pdf(file=io.BytesIO(data), strategy="vlm", vlm=VLM(provider))
    assert [(req.scope, req.content) for req in provider.requests] == [("document", data)]


def test_small_pdf_images_are_filtered_before_rendering():
    data = _pdf([(_text("Before", 300) + "q 60 0 0 40 12 160 cm /Img Do Q\n", _image())])
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider, min_image_width=61))
    skipped = next(element for element in elements if isinstance(element, Image))

    assert provider.requests == []
    assert skipped.metadata.vlm_status == "unsafe"
    assert skipped.metadata.vlm_source["skip_reason"] == "below_image_size_threshold"
    assert any(element.text == "Before" for element in elements)

    partition_pdf(file=io.BytesIO(data), vlm=VLM(provider, min_image_width=30))
    assert len(provider.requests) == 1


@pytest.mark.parametrize("kind", ["vector", "text"])
def test_overlay_keeps_unsafe_image_local(kind):
    cover = "0 g 20 165 20 15 re f" if kind == "vector" else _text("Private", 175)
    data = _pdf([("q 60 0 0 40 12 160 cm /Img Do Q\n" + cover, _image())])
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert provider.requests == []
    assert any(isinstance(el, Image) for el in elements)


def test_unverified_region_opt_in_sends_the_visible_crop():
    data = _pdf([("q 60 0 0 40 12 160 cm /Img Do Q\n" + "0 g 20 165 20 15 re f", _image())])
    provider = RecordingProvider()
    strict = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert provider.requests == []
    assert any(
        isinstance(element, Image)
        and element.metadata.vlm_source["skip_reason"] == "visible_region_unverified"
        for element in strict
    )

    fallback = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider, allow_unverified=True))
    assert len(provider.requests) == 1
    recognized = next(
        element for element in fallback if element.metadata.vlm_status == "recognized"
    )
    assert recognized.metadata.vlm_source["verified_region"] is False


def test_clipped_off_pixels_are_never_sent():
    data = _pdf([("q 42 160 30 40 re W n 60 0 0 40 12 160 cm /Img Do Q", _image())])
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert elements
    for request in provider.requests:
        with PILImage.open(io.BytesIO(request.content)) as image:
            assert (255, 0, 0) not in set(image.convert("RGB").getdata())


def test_scan_composed_of_image_strips_is_submitted_as_one_page():
    data = _pdf(
        [("q 240 0 0 160 0 0 cm /Img Do Q\nq 240 0 0 160 0 160 cm /Img Do Q", _image((240, 160)))]
    )
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert [el.text for el in elements] == ["Recognized 1"]
    assert len(provider.requests) == 1
    with PILImage.open(io.BytesIO(provider.requests[0].content)) as image:
        assert image.size == (240, 320)


@pytest.mark.parametrize("rotation", [0, 180])
def test_scanned_page_with_rotation_and_cropbox_is_submitted_as_one_page(rotation):
    data = _pdf(
        [("q 240 0 0 160 0 0 cm /Img Do Q\nq 240 0 0 160 0 160 cm /Img Do Q", _image((240, 160)))]
    )
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(data)))
    page = writer.pages[0]
    page[NameObject("/CropBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(240), NumberObject(160)]
    )
    if rotation:
        page[NameObject("/Rotate")] = NumberObject(rotation)
    source = io.BytesIO()
    writer.write(source)
    provider = RecordingProvider()
    partition_pdf(file=io.BytesIO(source.getvalue()), vlm=VLM(provider))

    assert len(provider.requests) == 1
    with PILImage.open(io.BytesIO(provider.requests[0].content)) as image:
        assert image.size == (240, 160)


def test_disjoint_images_without_text_are_recognized_and_anchored_separately():
    first = _image()
    second = PILImage.new("RGB", (40, 20), "green")
    data = _pdf(
        [
            (
                "q 30 0 0 20 10 240 cm /Upper Do Q\nq 40 0 0 20 150 60 cm /Lower Do Q",
                {"/Upper": first, "/Lower": second},
            )
        ]
    )
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert len(elements) == len(provider.requests) == 2
    for block, request, original, expected_box in zip(
        elements,
        provider.requests,
        (first, second),
        ((10, 60, 40, 80), (150, 240, 190, 260)),
        strict=True,
    ):
        assert block.metadata.page_number == 1
        points = block.metadata.coordinates.points
        assert (*points[0], *points[2]) == expected_box
        with PILImage.open(io.BytesIO(request.content)) as image:
            assert image.size == original.size
            assert image.convert("RGB").tobytes() == original.tobytes()


def test_clipped_nominal_tiles_can_only_be_sent_as_the_whole_page():
    upper = PILImage.new("RGB", (240, 160), "green")
    data = _pdf(
        [
            (
                "q 120 0 120 160 re W n 240 0 0 160 0 0 cm /Lower Do Q\n"
                "q 240 0 0 160 0 160 cm /Upper Do Q",
                {"/Lower": _image((240, 160)), "/Upper": upper},
            )
        ]
    )
    provider = RecordingProvider()
    partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))

    assert len(provider.requests) == 1
    with PILImage.open(io.BytesIO(provider.requests[0].content)) as image:
        assert image.size == (240, 320)


def test_failed_scan_preserves_hidden_text_and_page_break():
    data = _pdf(
        [("q 240 0 0 320 0 0 cm /Img Do Q\n" + _text("Existing", 200, hidden=True), _image())]
    )
    provider = RecordingProvider(fail=True)
    elements = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider), include_page_breaks=True)
    assert len(provider.requests) == 1
    assert any(isinstance(el, Image) and el.metadata.vlm_status == "failed" for el in elements)
    assert any(el.text == "Existing" for el in elements)
    assert isinstance(elements[-1], PageBreak)


@pytest.mark.parametrize(
    ("image_format", "media_type"), [("PNG", "image/png"), ("JPEG", "image/jpeg")]
)
def test_whole_image_sends_the_original_file(image_format, media_type):
    source = io.BytesIO()
    _image().save(source, image_format)
    provider = RecordingProvider()
    partition_image(file=io.BytesIO(source.getvalue()), strategy="vlm", vlm=VLM(provider))
    assert [(req.scope, req.media_type, req.content) for req in provider.requests] == [
        ("document", media_type, source.getvalue())
    ]


def test_unsupported_standalone_image_formats_are_rejected():
    provider = RecordingProvider()
    source = io.BytesIO()
    _image().save(source, "GIF")
    for strategy in ("vlm", "vlm_enrich"):
        with pytest.raises(UnsupportedFileFormatError):
            partition_image(
                file=io.BytesIO(source.getvalue()), strategy=strategy, vlm=VLM(provider)
            )
    assert provider.requests == []


@pytest.mark.parametrize("format", ["PNG", "JPEG"])
def test_standalone_mixed_sends_visible_pixels_not_metadata_and_reuses_cache(tmp_path, format):
    from PIL import ImageOps

    provider = RecordingProvider()
    cache = FileCache(tmp_path / "cache")
    for marker in ("first source", "second source"):
        source = io.BytesIO()
        exif = PILImage.Exif()
        exif[274], exif[270] = 6, marker
        _image().save(source, format, exif=exif)
        with PILImage.open(source) as image:
            expected = ImageOps.exif_transpose(image).convert("RGB")
        source.seek(0)
        elements = partition(
            file=source,
            metadata_filename=f"a.{format.lower()}",
            strategy="vlm_enrich",
            vlm=VLM(provider, cache),
        )
        assert elements[0].metadata.vlm_status == "recognized"
        assert len(provider.requests) == 1
        request = provider.requests[0]
        assert (request.scope, request.media_type) == ("image", "image/png")
        with PILImage.open(io.BytesIO(request.content)) as uploaded:
            assert not uploaded.getexif()
            assert uploaded.size == expected.size
            assert uploaded.tobytes() == expected.tobytes()


def test_native_pdf_in_mixed_mode_does_not_need_a_provider(monkeypatch):
    monkeypatch.setattr(
        VLM, "from_env", classmethod(lambda cls: pytest.fail("unexpected provider"))
    )
    result = partition_pdf(
        file=io.BytesIO(_pdf([(_text("Native", 240), None)])), strategy="vlm_enrich"
    )
    assert [element.text for element in result] == ["Native"]


def test_native_text_only_matches_fast_without_calling_provider():
    data = _pdf([(_text("Heading", 300) + _text("Body", 30), None)])
    provider = RecordingProvider()
    fast = partition_pdf(file=io.BytesIO(data), strategy="fast")
    mixed = partition_pdf(file=io.BytesIO(data), vlm=VLM(provider))
    assert [element.to_dict() for element in mixed] == [element.to_dict() for element in fast]
    assert provider.requests == []


def _visible_annotation(writer, rect):
    appearance = DecodedStreamObject()
    appearance.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(
                [NumberObject(0), NumberObject(0)]
                + [NumberObject(rect[2] - rect[0]), NumberObject(rect[3] - rect[1])]
            ),
        }
    )
    appearance.set_data(b"1 0 0 rg 0 0 1000 1000 re f")
    return DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject([NumberObject(value) for value in rect]),
            NameObject("/AP"): DictionaryObject({NameObject("/N"): writer._add_object(appearance)}),
        }
    )


def test_link_annotation_over_image_does_not_hide_the_picture():
    data = _pdf([(_text("Details", 300) + "q 60 0 0 40 12 160 cm /Img Do Q", _image())])
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(data)))
    writer.add_annotation(0, Link(rect=(12, 160, 72, 200), url="https://example.invalid/"))
    source = io.BytesIO()
    writer.write(source)
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(source.getvalue()), vlm=VLM(provider))

    assert len(provider.requests) == 1
    assert any(el.text == "Details" for el in elements)
    assert not any(isinstance(el, Image) and el.metadata.vlm_status == "unsafe" for el in elements)


def test_visible_annotation_over_image_keeps_it_local_without_suppressing_native_text():
    data = _pdf([(_text("Details", 300) + "q 60 0 0 40 12 160 cm /Img Do Q", _image())])
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(data)))
    writer.add_annotation(0, _visible_annotation(writer, (20, 170, 50, 190)))
    source = io.BytesIO()
    writer.write(source)
    provider = RecordingProvider()
    elements = partition_pdf(file=io.BytesIO(source.getvalue()), vlm=VLM(provider))

    assert provider.requests == []
    assert any(el.text == "Details" for el in elements)
    assert any(isinstance(el, Image) and el.metadata.vlm_status == "unsafe" for el in elements)


def test_visible_annotation_away_from_image_does_not_hide_the_picture():
    data = _pdf([(_text("Details", 300) + "q 60 0 0 40 12 160 cm /Img Do Q", _image())])
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(data)))
    writer.add_annotation(0, _visible_annotation(writer, (100, 220, 160, 280)))
    source = io.BytesIO()
    writer.write(source)
    provider = RecordingProvider()
    partition_pdf(file=io.BytesIO(source.getvalue()), vlm=VLM(provider))

    assert len(provider.requests) == 1


def test_picture_reused_in_presentation_rebinds_cached_result(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    picture = _image()
    pdf_path = tmp_path / "input.pdf"
    pptx_path = tmp_path / "input.pptx"
    pdf_path.write_bytes(_pdf([("q 60 0 0 40 12 160 cm /Img Do Q", picture)]))
    document = Presentation()
    document.slides.add_slide(document.slide_layouts[6])
    slide = document.slides.add_slide(document.slide_layouts[6])
    bitmap = io.BytesIO()
    picture.save(bitmap, format="PNG")
    slide.shapes.add_picture(bitmap, Inches(1), Inches(2), width=Inches(2))
    document.save(pptx_path)

    provider = RecordingProvider()
    vision = VLM(provider, cache=FileCache(tmp_path / "cache"))
    assert partition(filename=str(pdf_path), vlm=vision)[0].text == "Recognized 1"
    ppt = partition(filename=str(pptx_path), vlm=vision)
    assert any(el.text == "Recognized 1" and el.metadata.page_number == 2 for el in ppt)
    assert len(provider.requests) == 1
