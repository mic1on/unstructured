"""Offline native-path snapshots recorded on aae4b8b67abf36a3a4c8b43773251d670001d0f6."""

import json
import subprocess
import sys
from io import BufferedReader, BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import docx
import pptx
import pytest
from docx.oxml import OxmlElement
from pptx.util import Inches
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from unstructured_client.general import General

from test_unstructured.partition.test_vlm_office import bitmap, office_file
from test_unstructured.partition.test_vlm_pdf import _image, _pdf, _text
from unstructured.file_utils.model import FileType
from unstructured.partition import api, auto, image, pdf, strategies
from unstructured.partition import docx as word
from unstructured.partition import pptx as slides
from unstructured.vlm import runtime


def _office_bytes(document):
    """Give every ZIP member a constant timestamp, independent of the test clock."""
    output = BytesIO()
    with ZipFile(office_file(document)) as source, ZipFile(output, "w") as target:
        for name in sorted(source.namelist()):
            target.writestr(ZipInfo(name), source.read(name))
    return output.getvalue()


def _word_bytes():
    document = docx.Document()
    document.add_heading("Inventory", level=1)
    paragraph = document.add_paragraph(style="List Number")
    run = paragraph.add_run("Before")
    run.bold = True
    run.add_picture(bitmap())
    run.add_text(" after")
    run._r.append(OxmlElement("w:lastRenderedPageBreak"))
    paragraph.add_run("Continued").add_picture(bitmap())
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "In stock"
    table.cell(0, 1).paragraphs[0].add_run("42").add_picture(bitmap())
    return _office_bytes(document)


def _slide_bytes():
    presentation = pptx.Presentation()
    for title in ("First", "Hidden", "Last"):
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = title
        if title == "Hidden":
            slide.element.set("show", " false ")
        slide.shapes.add_picture(bitmap(), Inches(1), Inches(2))
        table = slide.shapes.add_table(1, 1, 0, Inches(4), Inches(2), Inches(1))
        table.table.cell(0, 0).text = f"{title} row"
    return _office_bytes(presentation)


def _pdf_bytes():
    data = _pdf(
        [
            (_text("contact@example.org", 200) + "q 60 0 0 40 12 90 cm /Img Do Q", _image()),
            (_text("support@example.org", 180), None),
        ]
    )
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(data)))
    writer.add_annotation(0, Link(rect=(12, 198, 130, 209), url="https://example.invalid/"))
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


INPUTS = {"docx": _word_bytes, "pptx": _slide_bytes, "pdf": _pdf_bytes}


def _native_output(extension, data):
    options = {
        "file": BytesIO(data),
        "metadata_filename": f"sample.{extension}",
        "metadata_last_modified": "2024-01-02T03:04:05",
        "unique_element_ids": False,
        "languages": ["eng"],
        "starting_page_number": 7,
        "include_page_breaks": True,
    }
    if extension == "pdf":
        elements = pdf.partition_pdf(strategy="fast", **options)
    elif extension == "pptx":
        elements = slides.partition_pptx(include_hidden_slides=False, **options)
    else:
        elements = auto.partition(**options)
    serialized = json.dumps([element.to_dict() for element in elements], sort_keys=True, indent=2)
    return (serialized + "\n").encode("utf-8")


@pytest.fixture(autouse=True)
def forbid_visual_processing(monkeypatch, mocker):
    monkeypatch.setenv("UNSTRUCTURED_VLM_ENDPOINT", "invalid-if-read")
    initialize = mocker.spy(runtime.VLMRun, "__init__")
    configure = mocker.spy(runtime.VLM, "from_env")
    resolve = mocker.spy(runtime, "resolve_vlm")
    for name in (
        "unstructured.vlm.runtime",
        "unstructured.partition.vlm_api",
        "unstructured.partition.vlm_auto",
        "unstructured.partition.vlm_word",
        "unstructured.partition.vlm_word_render",
        "unstructured.partition.vlm_slides",
        "unstructured.partition.vlm_office",
        "unstructured.partition.vlm_pdf",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    yield
    initialize.assert_not_called()
    configure.assert_not_called()
    resolve.assert_not_called()


def test_native_imports_do_not_load_visual_modules():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from unstructured.partition import api, auto, docx, image, pdf, pptx, strategies\n"
            "loaded = [name for name in sys.modules if name.startswith("
            "('unstructured.vlm', 'unstructured.partition.vlm_', 'unstructured_inference'))]\n"
            "assert not loaded, loaded",
        ],
        check=True,
    )


@pytest.mark.parametrize("extension", INPUTS)
def test_native_bytes(extension, mocker, monkeypatch):
    monkeypatch.setattr(word.DocxPartitionerOptions, "_PicturePartitionerCls", None)
    monkeypatch.setattr(slides.PptxPartitionerOptions, "_PicturePartitionerCls", None)
    paragraphs = mocker.spy(word._NullPicturePartitioner, "iter_elements")
    pictures = mocker.spy(slides._NullPicturePartitioner, "iter_elements")
    pages = mocker.spy(pdf, "_pdfminer_page_elements")
    annotations = mocker.spy(pdf, "check_annotations_within_element")

    actual = _native_output(extension, INPUTS[extension]())

    expected = Path(__file__).with_name("vlm_native") / f"{extension}.json"
    assert actual == expected.read_bytes()
    if extension == "docx":
        assert paragraphs.call_count == 3
        fragments = [call.args[0] for call in paragraphs.call_args_list]
        assert [len(fragment._p.xpath(".//w:drawing")) for fragment in fragments] == [0, 1, 1]
    elif extension == "pptx":
        assert pictures.call_count == 2
    else:
        assert pages.call_count == 2
        annotations.assert_called_once()


@pytest.mark.parametrize("file_type", [FileType.PDF, FileType.PNG, FileType.PPTX])
def test_auto_uses_registered_native_partitioner_and_preserves_options(file_type, mocker):
    partitioner = mocker.Mock(return_value=[])
    mocker.patch.object(auto._PartitionerLoader, "_partitioners", {file_type: partitioner})
    content = _slide_bytes() if file_type == FileType.PPTX else b"data"
    fetch = mocker.patch.object(
        auto,
        "safe_get",
        return_value=SimpleNamespace(content=content, headers={}, encoding=None),
    )
    url = "https://example.invalid/file"
    auto.partition(
        url=url,
        headers={"X-Test": "native"},
        ssl_verify=False,
        request_timeout=17,
        content_type=file_type.mime_type,
        strategy="auto",
        languages=["eng"],
        starting_page_number=9,
        infer_table_structure=True,
        metadata_filename="sample",
        extract_image_block_types=["Table"],
        hi_res_model_name="local",
    )

    fetch.assert_called_once_with(url, headers={"X-Test": "native"}, verify=False, timeout=17)
    partitioner.assert_called_once()
    options = partitioner.call_args.kwargs
    assert options.pop("file").read() == content
    specific = (
        {"encoding": None}
        if file_type == FileType.PPTX
        else {
            "url": None,
            "hi_res_model_name": "local",
            "extract_images_in_pdf": False,
            "extract_image_block_output_dir": None,
        }
    )
    assert options == {
        "filename": None,
        "metadata_filename": "sample",
        "strategy": "auto",
        "languages": ["eng"],
        "detect_language_per_element": False,
        "language_fallback": None,
        "infer_table_structure": True,
        "starting_page_number": 9,
        "extract_image_block_types": ["Table"],
        "extract_image_block_to_payload": False,
        **specific,
    }


def test_image_uses_native_validation_and_ocr_dispatch(mocker):
    with pytest.raises(ValueError, match="fast strategy is not available for image files"):
        image.partition_image(file=bitmap(), strategy="fast")
    ocr = mocker.patch.object(pdf, "_partition_pdf_or_image_with_ocr", return_value=[])
    stream = bitmap()
    image.partition_image(
        file=stream, strategy="ocr_only", languages=["eng"], starting_page_number=4
    )
    ocr.assert_called_once()
    options = ocr.call_args.kwargs
    assert options["is_image"] is True
    assert options["file"] is stream
    assert options["starting_page_number"] == 4
    assert options["ocr_languages"] == "eng"
    assert "vlm" not in options
    assert strategies.pdf_strategy_can_resolve_to_fast("auto") is True


def test_api_keeps_local_strategy_split_and_custom_retries(mocker):
    send = mocker.patch.object(General, "partition")
    send.return_value.status_code = 200
    send.return_value.raw_response.text = "[]"
    api.partition_via_api(
        file=BufferedReader(BytesIO(b"data")),
        metadata_filename="sample.pdf",
        strategy="fast",
        split_pdf_page=True,
        split_pdf_page_range=[1, 2],
        retries_initial_interval=3,
        retries_max_interval=15,
        retries_exponent=1.75,
        retries_max_elapsed_time=40,
        retries_connection_errors=False,
    )
    send.assert_called_once()
    options = send.call_args.kwargs
    params = options["request"].partition_parameters
    assert params.strategy == "fast"
    assert params.files.file_name == "sample.pdf"
    assert params.split_pdf_page is True
    assert params.split_pdf_page_range == [1, 2]
    retries = options["retries"]
    assert retries.retry_connection_errors is False
    assert retries.backoff.initial_interval == 3
    assert retries.backoff.max_interval == 15
    assert retries.backoff.exponent == 1.75
    assert retries.backoff.max_elapsed_time == 40


@pytest.mark.parametrize("strategy", ['"fast"', "vlm_unknown", None])
@pytest.mark.parametrize("by_path", [False, True])
def test_batch_preserves_native_form_and_default_redirects(strategy, by_path, tmp_path, mocker):
    post = mocker.patch.object(api.requests, "post")
    post.return_value.status_code = 200
    post.return_value.json.return_value = [[]]
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"data")
    source = (
        {"filenames": [str(path)]}
        if by_path
        else {"files": [BytesIO(b"data")], "metadata_filenames": [str(path)]}
    )
    form = {"strategy": strategy, "split_pdf_page": True, "split_pdf_page_range": [1, 2]}
    assert api.partition_multiple_via_api(**source, **form) == [[]]
    post.assert_called_once()
    assert post.call_args.kwargs["data"] == form
    assert "allow_redirects" not in post.call_args.kwargs
    assert post.call_args.kwargs["files"][0][1][0] == str(path)
