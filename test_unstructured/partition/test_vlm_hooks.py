"""Opt-in routing and occurrence state across native parser boundaries."""

from io import BufferedReader, BytesIO

import pytest
from unstructured_client.general import General

from test_unstructured.partition.test_vlm_disabled import _slide_bytes, _word_bytes
from test_unstructured.partition.test_vlm_office import RecordingProvider
from unstructured.partition import api
from unstructured.partition.auto import partition
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.docx import DocxPartitionerOptions, _DocxPartitioner, partition_docx
from unstructured.vlm import VLM, VLMConfigurationError
from unstructured.vlm.runtime import VLMRun


def test_one_word_occurrence_counter_across_rendered_page_breaks():
    provider = RecordingProvider()
    stream = BytesIO(_word_bytes())
    elements = partition(file=stream, vlm=VLM(provider), starting_page_number=7, languages=["eng"])
    assert [element.text for element in elements] == [
        "Inventory",
        "1. Before",
        "read from picture",
        "after",
        "",
        "Continued",
        "read from picture",
        "In stock 42",
        "read from picture",
    ]
    assert len(provider.images) == 1
    assert elements[2].metadata.vlm_source == {"paragraph": 2, "image": 1}
    assert elements[6].metadata.vlm_source == {"paragraph": 2, "image": 2}
    assert elements[6].metadata.page_number == 8
    assert elements[8].metadata.vlm_source["cell_path"] == [{"table": 1, "row": 1, "column": 2}]


def test_word_reuses_the_snapshot_but_not_occurrence_counters():
    data = _word_bytes()
    stream = BytesIO(data)
    options = DocxPartitionerOptions.load(
        file=stream,
        file_path=None,
        include_page_breaks=True,
        infer_table_structure=True,
        vlm_run=VLMRun(VLM(RecordingProvider())),
    )
    position = stream.tell()
    assert options.visual_source == data
    assert stream.tell() == position
    stream.close()

    def occurrences():
        return [
            element.metadata.vlm_source
            for element in _DocxPartitioner.iter_document_elements(options)
            if element.metadata.vlm_source
        ]

    first = occurrences()
    assert len(first) == 3
    assert occurrences() == first


def test_auto_rejects_whole_office_before_reading_provider_settings(monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_VLM_ENDPOINT", "invalid-if-read")
    with pytest.raises(UnsupportedFileFormatError, match="vlm supports PDF, PNG and JPEG only"):
        partition(file=BytesIO(_slide_bytes()), strategy="vlm")


def test_local_word_strategy_conflict_precedes_file_validation():
    with pytest.raises(VLMConfigurationError, match="local-only strategy"):
        partition_docx(file=BytesIO(b"bad"), strategy="fast", vlm=VLM(RecordingProvider()))


def test_single_and_batch_keep_distinct_transport_policies(mocker):
    retries = mocker.spy(api, "get_retries_config")
    send = mocker.patch.object(General, "partition")
    send.return_value.status_code = 200
    send.return_value.raw_response.text = "[]"
    api.partition_via_api(
        file=BufferedReader(BytesIO(b"data")),
        metadata_filename="sample.pdf",
        strategy="'vlm'",
        split_pdf_page=True,
        retries_max_interval=5,
    )
    retries.assert_not_called()
    assert send.call_args.kwargs["retries"] is None
    assert send.call_args.kwargs["request"].partition_parameters.split_pdf_page is False

    post = mocker.patch.object(api.requests, "post")
    post.return_value.status_code = 200
    post.return_value.json.return_value = [[]]
    api.partition_multiple_via_api(
        files=[BytesIO(b"data")],
        metadata_filenames=["sample.pdf"],
        strategy="'vlm_enrich'",
        split_pdf_page=True,
    )
    assert post.call_args.kwargs["allow_redirects"] is False
    assert post.call_args.kwargs["data"] == {"strategy": "vlm_enrich", "split_pdf_page": True}
