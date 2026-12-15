from __future__ import annotations

import hashlib
import io
import json
import math
import os
import struct
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Callable

from unstructured.documents.elements import (
    Element,
    ElementMetadata,
    Formula,
    Image,
    NarrativeText,
    PageBreak,
    Table,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.utils.constants import PartitionStrategy
from unstructured.vlm.cache import FileCache
from unstructured.vlm.types import (
    VLMBlock,
    VLMCache,
    VLMConfigurationError,
    VLMProvider,
    VLMRequest,
    VLMServiceError,
)

if TYPE_CHECKING:
    from PIL.Image import Image as Bitmap

_CLASSES = {
    "Text": Text,
    "Title": Title,
    "NarrativeText": NarrativeText,
    "Table": Table,
    "Formula": Formula,
    "Image": Image,
}


@dataclass(frozen=True)
class VLM:
    provider: VLMProvider
    cache: VLMCache | None = None
    min_image_width: int | float = 0
    min_image_height: int | float = 0
    min_image_pixels: int | float = 0
    allow_unverified: bool = False

    def __post_init__(self) -> None:
        thresholds = {
            "min_image_width": self.min_image_width,
            "min_image_height": self.min_image_height,
            "min_image_pixels": self.min_image_pixels,
        }
        for name, value in thresholds.items():
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise VLMConfigurationError(f"{name} must be a finite non-negative number")
        if not isinstance(self.allow_unverified, bool):
            raise VLMConfigurationError("allow_unverified must be a boolean")

    @classmethod
    def _threshold(cls, name: str) -> int | float:
        raw = os.getenv(f"UNSTRUCTURED_VLM_{name.upper()}")
        if raw is None:
            return 0
        try:
            value = float(raw)
        except ValueError:
            raise VLMConfigurationError(
                f"UNSTRUCTURED_VLM_{name.upper()} must be a finite non-negative number"
            ) from None
        if not math.isfinite(value) or value < 0:
            raise VLMConfigurationError(
                f"UNSTRUCTURED_VLM_{name.upper()} must be a finite non-negative number"
            )
        return value

    @classmethod
    def _flag(cls, name: str) -> bool:
        raw = os.getenv(f"UNSTRUCTURED_VLM_{name.upper()}")
        if raw is None:
            return False
        value = raw.strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"", "0", "false", "no", "off"}:
            return False
        raise VLMConfigurationError(f"UNSTRUCTURED_VLM_{name.upper()} must be a boolean")

    @classmethod
    def from_env(cls) -> VLM:
        from unstructured.vlm.paddle import PaddleJobs

        directory = os.getenv("UNSTRUCTURED_VLM_CACHE_DIR")
        return cls(
            PaddleJobs.from_env(),
            FileCache(directory) if directory else None,
            min_image_width=cls._threshold("min_image_width"),
            min_image_height=cls._threshold("min_image_height"),
            min_image_pixels=cls._threshold("min_image_pixels"),
            allow_unverified=cls._flag("allow_unverified"),
        )


def vlm_request_policy(
    strategy: str, request_kwargs: dict[str, Any], *, batch: bool
) -> tuple[Callable[..., None], dict[str, bool]]:
    """Validate visual options and select the single SDK or batch HTTP transport policy."""
    for option in ("split_pdf_page_range", "vlm_model_provider", "vlm_model"):
        if request_kwargs.get(option) is not None:
            raise ValueError(f"{option} is not supported by the self-hosted VLM strategies")
    request_kwargs["strategy"] = strategy
    if batch:
        return _no_retries, {"allow_redirects": False}
    request_kwargs["split_pdf_page"] = False
    return _no_retries, {}


def _no_retries(**options: Any) -> None:
    """Do not build a retry configuration for a paid request."""
    return None


def resolve_office(
    strategy: str | None,
    vlm: VLM | VLMRun | None,
    *,
    default_strategy: str = PartitionStrategy.AUTO,
) -> tuple[str, VLMRun]:
    if strategy == PartitionStrategy.VLM:
        raise UnsupportedFileFormatError("The vlm strategy supports PDF, PNG and JPEG only.")
    resolved, run = resolve_vlm(strategy, vlm, default_strategy=default_strategy)
    assert resolved is not None
    assert run is not None
    return resolved, run


def resolve_vlm(
    strategy: str | None,
    vlm: VLM | VLMRun | None,
    *,
    default_strategy: str | None = "auto",
    file_type: FileType | None = None,
) -> tuple[str | None, VLMRun | None]:
    if file_type is not None:
        if strategy == PartitionStrategy.VLM:
            if file_type not in (FileType.PDF, FileType.PNG, FileType.JPG):
                raise UnsupportedFileFormatError("vlm supports PDF, PNG and JPEG only.")
        elif file_type not in (
            FileType.PDF,
            FileType.DOCX,
            FileType.PPTX,
            FileType.PNG,
            FileType.JPG,
        ):
            raise UnsupportedFileFormatError("vlm_enrich supports PDF, DOCX, PPTX, PNG and JPEG.")
    if vlm is not None and strategy in (None, default_strategy, PartitionStrategy.AUTO):
        strategy = PartitionStrategy.VLM_ENRICH
    if strategy not in (PartitionStrategy.VLM_ENRICH, PartitionStrategy.VLM):
        if vlm is not None:
            raise VLMConfigurationError("vlm cannot be combined with a local-only strategy")
        return strategy, None
    if isinstance(vlm, VLMRun):
        return strategy, vlm
    if vlm is not None and not isinstance(vlm, VLM):
        raise VLMConfigurationError("vlm must be a VLM configuration")
    if vlm is None and strategy == PartitionStrategy.VLM:
        vlm = VLM.from_env()
    return strategy, VLMRun(vlm)


class VLMRun:
    """One partition call's local memo; never shared implicitly by a reusable VLM instance."""

    def __init__(self, vision: VLM | None):
        self._config = vision
        self.memo: dict[str, list[VLMBlock]] = {}
        self.failed_images: set[str] = set()

    @cached_property
    def vision(self) -> VLM:
        return self._config if self._config is not None else VLM.from_env()

    @cached_property
    def identity(self) -> dict:
        return self.vision.provider.identity

    @property
    def allow_unverified(self) -> bool:
        return self.vision.allow_unverified

    @cached_property
    def fingerprint(self) -> bytes:
        return json.dumps(
            [1, self.identity], sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()

    def _key(self, scope: str, media_type: str, digest: bytes) -> str:
        return hashlib.sha256(
            b"\0".join([self.fingerprint, scope.encode(), media_type.encode(), digest])
        ).hexdigest()

    def _get(self, key: str, scope: str) -> list[VLMBlock] | None:
        if key not in self.memo and self.vision.cache is not None:
            blocks = self.vision.cache.get(key)
            if blocks is not None:
                self.memo[key] = blocks
                logger.info("VLM cache hit: scope=%s blocks=%d", scope, len(blocks))
        return self.memo.get(key)

    def _recognize(self, key: str, request: VLMRequest) -> list[VLMBlock]:
        try:
            blocks = self.vision.provider.recognize(request)
            if not isinstance(blocks, list) or not all(isinstance(b, VLMBlock) for b in blocks):
                raise ValueError("Invalid VLM response")
            if request.scope == "image" and any(block.page != 1 for block in blocks):
                raise ValueError("Unexpected pages for a single image")
        except Exception:
            raise VLMServiceError(
                "VLM recognition failed; the request was not resubmitted"
            ) from None
        self.memo[key] = blocks
        if self.vision.cache is not None:
            try:
                self.vision.cache.set(key, blocks)
            except OSError:
                logger.warning("VLM result could not be persisted; returning recognized content")
        return blocks

    def _element(self, block: VLMBlock, source: ElementMetadata) -> Element:
        meta = deepcopy(source)
        meta.vlm_status = "no_content" if block.kind == "Image" and not block.text else "recognized"
        origin = {
            "type": "vlm",
            "provider": str(self.identity.get("provider", "custom")),
            "model": str(self.identity.get("model", "unspecified")),
        }
        meta.enrichment_origins = {"text": [origin]}
        if block.kind == "Table":
            meta.table_extraction_method = "vlm"
            if block.text_as_html:
                meta.text_as_html = block.text_as_html
                meta.enrichment_origins["text_as_html"] = [origin.copy()]
        return _CLASSES[block.kind](text=block.text, metadata=meta)

    @staticmethod
    def _placeholder(metadata: ElementMetadata, status: str) -> list[Element]:
        meta = deepcopy(metadata)
        meta.vlm_status = status
        return [Image(text="", metadata=meta)]

    def skipped(
        self, metadata: ElementMetadata, reason: str = "visible_region_unverified"
    ) -> list[Element]:
        elements = self._placeholder(metadata, "unsafe")
        elements[0].metadata.vlm_source = {**(metadata.vlm_source or {}), "skip_reason": reason}
        return elements

    def below_image_size_threshold(self, width: int | float, height: int | float) -> bool:
        vision = self.vision
        return (
            width < vision.min_image_width
            or height < vision.min_image_height
            or width * height < vision.min_image_pixels
        )

    def below_visible_size_threshold(self, width: int | float, height: int | float) -> bool:
        vision = self.vision
        return width < vision.min_image_width or height < vision.min_image_height

    def image(self, image: Bitmap, metadata: ElementMetadata) -> list[Element]:
        from PIL import Image as PILImage

        if self.below_image_size_threshold(image.width, image.height):
            return self.skipped(metadata, "below_image_size_threshold")
        rgba = image.convert("RGBA")
        visible = PILImage.new("RGB", rgba.size, "white")
        visible.paste(rgba, mask=rgba.getchannel("A"))
        digest = hashlib.sha256(struct.pack(">II", *visible.size))
        digest.update(visible.tobytes())
        key = self._key("image", "image/png", digest.digest())
        if key in self.failed_images:
            return self._placeholder(metadata, "failed")
        try:
            blocks = self._get(key, "image")
            if blocks is None:
                buffer = io.BytesIO()
                visible.save(buffer, format="PNG")
                blocks = self._recognize(key, VLMRequest("image", "image/png", buffer.getvalue()))
        except (OSError, VLMServiceError):
            self.failed_images.add(key)
            return self._placeholder(metadata, "failed")
        if not blocks:
            return self._placeholder(metadata, "no_content")
        return [self._element(block, metadata) for block in blocks]

    def document(
        self,
        data: bytes,
        media_type: str,
        metadata: ElementMetadata,
        *,
        starting_page_number: int = 1,
        include_page_breaks: bool = False,
    ) -> list[Element]:
        key = self._key("document", media_type, hashlib.sha256(data).digest())
        blocks = self._get(key, "document")
        if blocks is None:
            blocks = self._recognize(key, VLMRequest("document", media_type, data))
        elements: list[Element] = []
        previous_page = None
        for block in blocks or [VLMBlock(text="", kind="Image")]:
            page = starting_page_number + block.page - 1
            if include_page_breaks and previous_page is not None and page != previous_page:
                elements.append(
                    PageBreak(text="", metadata=ElementMetadata(page_number=previous_page))
                )
            element = self._element(block, metadata)
            element.metadata.page_number = page
            elements.append(element)
            previous_page = page
        return elements
