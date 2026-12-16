"""Bind one visual run without copying it or changing the shared partitioner cache."""

from __future__ import annotations

from functools import partial

from unstructured.file_utils.model import FileType
from unstructured.partition.auto import Partitioner, _PartitionerLoader
from unstructured.vlm.runtime import VLM, VLMRun, resolve_vlm


def visual_partitioner(
    file_type: FileType, strategy: str, vlm: VLM | None
) -> tuple[str, _PartitionerLoader]:
    resolved, run = resolve_vlm(strategy, vlm, file_type=file_type)
    assert resolved is not None
    assert run is not None
    return resolved, _VisualPartitionerLoader(run)


class _VisualPartitionerLoader(_PartitionerLoader):
    def __init__(self, run: VLMRun):
        self._run = run

    def get(self, file_type: FileType) -> Partitioner:
        """Visual PDF and image paths don't require the native inference extras."""
        if file_type == FileType.PDF:
            from unstructured.partition.pdf import partition_pdf

            return partial(partition_pdf, vlm=self._run)
        if file_type in (FileType.PNG, FileType.JPG):
            from unstructured.partition.image import partition_image

            return partial(partition_image, vlm=self._run)
        return partial(super().get(file_type), vlm=self._run)
