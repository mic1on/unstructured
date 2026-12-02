"""Opt-in visual document recognition for Unstructured partitioners."""

from unstructured.vlm.cache import FileCache
from unstructured.vlm.paddle import PaddleJobs
from unstructured.vlm.runtime import VLM
from unstructured.vlm.types import (
    VLMBlock,
    VLMCache,
    VLMConfigurationError,
    VLMProvider,
    VLMRequest,
    VLMServiceError,
)

__all__ = [
    "VLM",
    "FileCache",
    "PaddleJobs",
    "VLMBlock",
    "VLMCache",
    "VLMConfigurationError",
    "VLMProvider",
    "VLMRequest",
    "VLMServiceError",
]
