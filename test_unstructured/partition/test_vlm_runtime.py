from __future__ import annotations

import logging
from io import BytesIO

import pytest
from PIL import Image as Bitmap

from unstructured.documents.elements import ElementMetadata, Image, PageBreak, Table, Text
from unstructured.partition.auto import partition
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.vlm import VLM, FileCache, VLMBlock, VLMConfigurationError, VLMServiceError
from unstructured.vlm.runtime import resolve_vlm


class Recorder:
    def __init__(self, blocks=None, model="first"):
        self.blocks = [VLMBlock(text="readable")] if blocks is None else blocks
        self.identity = {"provider": "test", "model": model}
        self.requests = []

    def recognize(self, request):
        self.requests.append(request)
        if isinstance(self.blocks, Exception):
            raise self.blocks
        return self.blocks


def test_pixels_are_reused_but_source_positions_are_not(tmp_path):
    provider = Recorder([VLMBlock(text="two cells", kind="Table", text_as_html="<table/>")])
    cache_dir = tmp_path / "cache"
    pixels = Bitmap.new("RGB", (9, 6), "navy")
    pixels.info["exif"] = b"hidden source payload"
    for page_number in (3, 7):
        vision = VLM(provider, cache=FileCache(cache_dir))
        _, run = resolve_vlm("auto", vision)
        result = run.image(pixels, ElementMetadata(page_number=page_number, filename="source.pdf"))
        assert len(result) == 1
        assert isinstance(result[0], Table)
        assert result[0].metadata.text_as_html == "<table/>"
        assert result[0].metadata.page_number == page_number
    assert len(provider.requests) == 1
    assert b"hidden source payload" not in provider.requests[0].content
    with Bitmap.open(BytesIO(provider.requests[0].content)) as uploaded:
        assert uploaded.tobytes() == pixels.tobytes()
    stored = next(cache_dir.rglob("*.json")).read_text()
    assert "source.pdf" not in stored
    assert "page_number" not in stored
    run.image(pixels.crop((1, 0, 9, 6)), ElementMetadata())
    another = Recorder(model="updated")
    resolve_vlm("auto", VLM(another, FileCache(cache_dir)))[1].image(pixels, ElementMetadata())
    assert len(provider.requests) == 2
    assert len(another.requests) == 1


def test_no_persistent_cache_unless_supplied_and_empty_success_is_cached():
    provider = Recorder([])
    vision = VLM(provider)
    pixels = Bitmap.new("RGBA", (4, 4), (50, 30, 99, 0))
    for _ in range(2):
        mode, run = resolve_vlm("auto", vision)
        assert mode == "vlm_enrich"
        for page in (1, 2):
            result = run.image(pixels, ElementMetadata(page_number=page))
            assert isinstance(result[0], Image)
            assert result[0].metadata.vlm_status == "no_content"
    assert len(provider.requests) == 2
    assert Bitmap.open(BytesIO(provider.requests[0].content)).getpixel((0, 0)) == (255, 255, 255)


def test_persistent_cache_hit_is_logged(tmp_path, caplog):
    provider = Recorder()
    pixels = Bitmap.new("RGB", (3, 3), "red")
    cache = FileCache(tmp_path)
    resolve_vlm("auto", VLM(provider, cache))[1].image(pixels, ElementMetadata())
    caplog.set_level(logging.INFO, logger="unstructured")
    resolve_vlm("auto", VLM(provider, cache))[1].image(pixels, ElementMetadata())
    assert "VLM cache hit: scope=image blocks=1" in "\n".join(
        record.getMessage() for record in caplog.records
    )
    assert len(provider.requests) == 1


def test_document_cache_is_separate_and_restores_page_offsets(tmp_path):
    provider = Recorder([VLMBlock(text="cover", page=1), VLMBlock(text="body", page=2)])
    vision = VLM(provider, FileCache(tmp_path))
    for offset in (1, 10):
        mode, run = resolve_vlm("vlm", vision)
        result = run.document(
            b"fixture",
            "application/pdf",
            ElementMetadata(),
            starting_page_number=offset,
            include_page_breaks=True,
        )
        assert mode == "vlm"
        assert [
            (el.text, el.metadata.page_number) for el in result if not isinstance(el, PageBreak)
        ] == [
            ("cover", offset),
            ("body", offset + 1),
        ]
        assert any(isinstance(el, PageBreak) for el in result)
    assert [request.scope for request in provider.requests] == ["document"]
    run.document(b"different", "application/pdf", ElementMetadata())
    assert len(provider.requests) == 2


def test_size_thresholds_filter_mixed_images_but_not_whole_files():
    provider = Recorder()
    vision = VLM(
        provider,
        min_image_width=128,
        min_image_height=64,
        min_image_pixels=10_000,
    )
    _, run = resolve_vlm("vlm_enrich", vision)
    narrow = run.image(Bitmap.new("RGB", (127, 200)), ElementMetadata(page_number=1))
    low_area = run.image(Bitmap.new("RGB", (128, 64)), ElementMetadata(page_number=2))

    assert not provider.requests
    for element, page in zip(narrow + low_area, (1, 2), strict=True):
        assert isinstance(element, Image)
        assert element.metadata.vlm_status == "unsafe"
        assert element.metadata.page_number == page
        assert element.metadata.vlm_source["skip_reason"] == "below_image_size_threshold"

    result = run.document(b"small-fixture", "application/pdf", ElementMetadata())
    assert [element.text for element in result] == ["readable"]
    assert [(request.scope, request.content) for request in provider.requests] == [
        ("document", b"small-fixture")
    ]


def test_default_vlm_keeps_small_images_and_validates_environment(monkeypatch):
    provider = Recorder()
    resolve_vlm("vlm_enrich", VLM(provider))[1].image(Bitmap.new("RGB", (2, 2)), ElementMetadata())
    assert len(provider.requests) == 1

    monkeypatch.setenv("UNSTRUCTURED_VLM_ENDPOINT", "https://example.invalid/jobs")
    monkeypatch.setenv("UNSTRUCTURED_VLM_MIN_IMAGE_WIDTH", "128")
    monkeypatch.setenv("UNSTRUCTURED_VLM_MIN_IMAGE_HEIGHT", "64")
    monkeypatch.setenv("UNSTRUCTURED_VLM_MIN_IMAGE_PIXELS", "10000")
    configured = VLM.from_env()
    assert (
        configured.min_image_width,
        configured.min_image_height,
        configured.min_image_pixels,
    ) == (128, 64, 10000)
    assert configured.allow_unverified is False
    monkeypatch.setenv("UNSTRUCTURED_VLM_ALLOW_UNVERIFIED", "true")
    assert VLM.from_env().allow_unverified is True
    monkeypatch.setenv("UNSTRUCTURED_VLM_ALLOW_UNVERIFIED", "maybe")
    with pytest.raises(VLMConfigurationError):
        VLM.from_env()
    with pytest.raises(VLMConfigurationError):
        VLM(Recorder(), allow_unverified="yes")
    for name, value in (
        ("WIDTH", "-1"),
        ("HEIGHT", "nan"),
        ("PIXELS", "abc"),
    ):
        monkeypatch.setenv(f"UNSTRUCTURED_VLM_MIN_IMAGE_{name}", value)
        with pytest.raises(VLMConfigurationError):
            VLM.from_env()


def test_failures_remain_at_image_position_and_are_not_cached(tmp_path):
    provider = Recorder(TimeoutError("secret in upstream message"))
    vision = VLM(provider, FileCache(tmp_path))
    mode, run = resolve_vlm("auto", vision)
    pixels = Bitmap.new("RGB", (2, 2))
    meta = ElementMetadata(page_number=5)
    assert run.image(pixels, meta)[0].metadata.vlm_status == "failed"
    assert len(provider.requests) == 1
    assert not list(tmp_path.glob("*.json"))
    with pytest.raises(VLMServiceError) as exc:
        run.document(b"data", "application/pdf", meta)
    assert "secret" not in str(exc.value)
    assert len(provider.requests) == 2
    provider.blocks = [VLMBlock(text="recovered")]
    repeated = run.image(pixels, ElementMetadata(page_number=6))[0]
    assert repeated.metadata.vlm_status == "failed"
    assert repeated.metadata.page_number == 6
    assert len(provider.requests) == 2
    _, run = resolve_vlm("auto", vision)
    assert isinstance(run.image(pixels, meta)[0], Text)
    assert len(provider.requests) == 3
    assert run.skipped(meta)[0].metadata.vlm_status == "unsafe"
    assert len(provider.requests) == 3


def test_environment_cannot_enable_default_or_unsupported_formats(monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_VLM_ENDPOINT", "not configured correctly")
    assert resolve_vlm("auto", None) == ("auto", None)
    with pytest.raises(VLMConfigurationError):
        resolve_vlm("vlm", None)
    vision = VLM(Recorder())
    with pytest.raises(UnsupportedFileFormatError):
        partition(file=BytesIO(b"plain"), metadata_filename="data.txt", vlm=vision)
    with pytest.raises(VLMConfigurationError):
        resolve_vlm("ocr_only", vision)
    assert not vision.provider.requests
