"""Synchronous recognition contracts. Results describe the input, not the containing document."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol


class VLMConfigurationError(ValueError):
    """The requested strategy has no usable provider or is incompatible with its settings."""


class VLMServiceError(RuntimeError):
    """Recognition did not complete successfully."""


@dataclass(frozen=True)
class VLMRequest:
    scope: Literal["image", "document"]
    media_type: str
    content: bytes


@dataclass(frozen=True)
class VLMBlock:
    text: str
    kind: Literal["Text", "NarrativeText", "Title", "Table", "Formula", "Image"] = "NarrativeText"
    page: int = 1
    text_as_html: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in {"Text", "NarrativeText", "Title", "Table", "Formula", "Image"}:
            raise ValueError("Invalid VLM block type")
        if type(self.page) is not int or self.page < 1 or not isinstance(self.text, str):
            raise ValueError("Invalid VLM block")
        if self.text_as_html is not None and not isinstance(self.text_as_html, str):
            raise ValueError("Invalid table HTML")


class VLMProvider(Protocol):
    @property
    def identity(self) -> dict[str, Any]:
        """JSON-serializable model/configuration fingerprint. Must not contain credentials."""
        ...

    def recognize(self, request: VLMRequest) -> list[VLMBlock]:
        """Return blocks in reading order; [] means successful recognition with no content."""
        ...


class VLMCache(Protocol):
    def get(self, key: str) -> list[VLMBlock] | None: ...

    def set(self, key: str, blocks: list[VLMBlock]) -> None: ...
