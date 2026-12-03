"""PaddleOCR-VL Jobs adapter; one submission, bounded polling, credential-free result download."""

from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import nh3
import requests

from unstructured.common.html_table import HtmlTable
from unstructured.logger import logger
from unstructured.vlm.types import VLMBlock, VLMConfigurationError, VLMRequest, VLMServiceError

DEFAULT_ENDPOINT = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_MODEL = "PaddleOCR-VL-1.6"
_MAX_RESULT = 32 * 1024**2
_PICTURE_LABELS = {"image", "figure", "picture"}
_IMAGE_REFERENCE = re.compile(r"\s*(?:!\[[^\]]*\]\([^)]+\)|<img\b[^>]*>)\s*", re.IGNORECASE)
_RESULT_HOST = re.compile(r"paddleocr-store(?:-[a-z0-9]+)?\.bj\.bcebos\.com", re.IGNORECASE)


def _page_blocks(page: dict[str, Any], number: int) -> list[VLMBlock]:
    structured = page.get("prunedResult", {}).get("parsing_res_list")
    markdown = page.get("markdown", {}).get("text")
    blocks: list[VLMBlock] = []
    if structured is not None:
        if not isinstance(structured, list):
            raise ValueError("Invalid layout result")
        for item in structured:
            label, content = item["block_label"], item.get("block_content")
            if not isinstance(label, str):
                raise ValueError("Invalid block label")
            if label in _PICTURE_LABELS:
                continue
            if not isinstance(content, str):
                raise ValueError("Missing block content")
            if not content.strip() or (
                label in {"chart", "seal"} and _IMAGE_REFERENCE.fullmatch(content)
            ):
                continue
            if label == "table" and re.search(r"<table\b", content, re.IGNORECASE):
                html = nh3.clean(
                    content,
                    tags={"table", "tr", "td", "th", "thead", "tfoot", "tbody", "br"},
                    attributes={"td": {"rowspan", "colspan"}, "th": {"rowspan", "colspan"}},
                )
                table = HtmlTable.from_html_text(html)
                blocks.append(VLMBlock(table.text, "Table", number, table.html))
            else:
                kind = (
                    "Table"
                    if label == "table"
                    else "Title"
                    if "title" in label
                    else "Formula"
                    if "formula" in label
                    else "NarrativeText"
                )
                blocks.append(VLMBlock(content, kind, number))
        if structured or not markdown:
            return blocks
    if not isinstance(markdown, str):
        raise ValueError("Missing layout result")
    if not markdown.strip() or _IMAGE_REFERENCE.fullmatch(markdown):
        return []
    return [VLMBlock(markdown, "Text", number)]


def _decode_result(content: bytes) -> list[VLMBlock]:
    blocks: list[VLMBlock] = []
    number = 0
    for line in content.splitlines():
        if not line.strip():
            continue
        pages = json.loads(line)["result"]["layoutParsingResults"]
        if not isinstance(pages, list) or not pages:
            raise ValueError("Missing result pages")
        for page in pages:
            number += 1
            blocks.extend(_page_blocks(page, number) or [VLMBlock("", "Image", number)])
    if not number:
        raise ValueError("Empty result stream")
    return blocks


def _url(url: str):
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise VLMConfigurationError("Invalid VLM service URL") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or "\\" in url
        or any(ord(char) < 33 or ord(char) == 127 for char in url)
    ):
        raise VLMConfigurationError("Invalid VLM service URL")
    return parsed


@dataclass(frozen=True)
class PaddleJobs:
    endpoint: str = DEFAULT_ENDPOINT
    token: str = field(default="", repr=False)
    model: str = DEFAULT_MODEL
    options: dict[str, Any] = field(default_factory=dict)
    result_hosts: tuple[str, ...] = ()
    timeout: float = 180.0
    poll_interval: float = 2.0

    def __post_init__(self) -> None:
        endpoint = _url(self.endpoint)
        if endpoint.query or not self.model.strip():
            raise VLMConfigurationError("Invalid VLM endpoint or model")
        if self.endpoint.rstrip("/") == DEFAULT_ENDPOINT and not self.token:
            raise VLMConfigurationError("UNSTRUCTURED_VLM_TOKEN is required for AI Studio")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise VLMConfigurationError("VLM timeout must be positive")
        if not math.isfinite(self.poll_interval) or self.poll_interval <= 0:
            raise VLMConfigurationError("VLM poll interval must be positive")

    @classmethod
    def from_env(cls) -> PaddleJobs:
        return cls(
            endpoint=os.getenv("UNSTRUCTURED_VLM_ENDPOINT") or DEFAULT_ENDPOINT,
            token=os.getenv("UNSTRUCTURED_VLM_TOKEN", ""),
            model=os.getenv("UNSTRUCTURED_VLM_MODEL") or DEFAULT_MODEL,
            result_hosts=tuple(
                host.strip().lower()
                for host in os.getenv("UNSTRUCTURED_VLM_RESULT_HOSTS", "").split(",")
                if host.strip()
            ),
        )

    @property
    def identity(self) -> dict[str, Any]:
        return {
            "provider": "paddle-jobs",
            "endpoint": self.endpoint.rstrip("/"),
            "model": self.model,
            "options": self.options,
            "mapping": 2,
        }

    def _allow_result(self, url: str) -> None:
        source, target = _url(self.endpoint), _url(url)
        if (source.scheme, source.netloc.lower()) == (target.scheme, target.netloc.lower()):
            return
        match = _RESULT_HOST.fullmatch(target.hostname or "")
        if (
            source.hostname == urlsplit(DEFAULT_ENDPOINT).hostname
            and target.scheme == "https"
            and match is not None
            and target.netloc.lower() == match.group(0).lower()
        ):
            return
        if target.scheme != "https" or target.netloc.lower() not in self.result_hosts:
            raise VLMServiceError(f"Jobs result host is not allowed: {target.hostname}")

    def recognize(self, request: VLMRequest) -> list[VLMBlock]:
        suffix = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            request.media_type
        ]
        started = time.monotonic()
        logger.info(
            "VLM request started: scope=%s media_type=%s bytes=%d model=%s endpoint=%s",
            request.scope,
            request.media_type,
            len(request.content),
            self.model,
            urlsplit(self.endpoint).netloc,
        )
        deadline = time.monotonic() + self.timeout

        def remaining() -> float:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise VLMServiceError("VLM deadline exceeded")
            return min(seconds, 30.0)

        def read(session, method: str, url: str, limit: int, **kwargs) -> bytes:
            host = urlsplit(url).hostname or ""
            call_started = time.monotonic()
            try:
                with session.request(
                    method, url, timeout=remaining(), allow_redirects=False, stream=True, **kwargs
                ) as response:
                    if not 200 <= response.status_code < 300:
                        logger.warning(
                            "VLM HTTP request failed: method=%s host=%s status=%d elapsed=%.2fs",
                            method,
                            host,
                            response.status_code,
                            time.monotonic() - call_started,
                        )
                        raise VLMServiceError(f"VLM service returned HTTP {response.status_code}")
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        remaining()
                        if len(body) + len(chunk) > limit:
                            raise VLMServiceError("VLM response size exceeded")
                        body.extend(chunk)
                    logger.info(
                        "VLM HTTP request: method=%s host=%s status=%d bytes=%d elapsed=%.2fs",
                        method,
                        host,
                        response.status_code,
                        len(body),
                        time.monotonic() - call_started,
                    )
                    return bytes(body)
            except VLMServiceError:
                raise
            except Exception as exc:
                logger.warning(
                    "VLM HTTP request failed: method=%s host=%s error=%s elapsed=%.2fs",
                    method,
                    host,
                    type(exc).__name__,
                    time.monotonic() - call_started,
                )
                raise

        endpoint = self.endpoint.rstrip("/")
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        with requests.Session() as session:
            session.trust_env = False
            body = read(
                session,
                "POST",
                endpoint,
                65536,
                headers=headers,
                files={"file": (f"input.{suffix}", request.content, request.media_type)},
                data={"model": self.model, "optionalPayload": json.dumps(self.options)},
            )
            job = json.loads(body)["data"]["jobId"]
            if not isinstance(job, str) or not re.fullmatch(r"[\w-]{1,256}", job, re.ASCII):
                raise VLMServiceError("Invalid VLM job identifier")
            logger.info("VLM job submitted: job=%s elapsed=%.2fs", job, time.monotonic() - started)
            while True:
                body = read(session, "GET", f"{endpoint}/{job}", 65536, headers=headers)
                status = json.loads(body)["data"]
                logger.info(
                    "VLM job poll: job=%s state=%s elapsed=%.2fs",
                    job,
                    status["state"],
                    time.monotonic() - started,
                )
                if status["state"] == "done":
                    break
                if status["state"] not in {"pending", "running"}:
                    raise VLMServiceError("VLM job failed")
                time.sleep(min(self.poll_interval, remaining()))
            logger.info("VLM job completed: job=%s elapsed=%.2fs", job, time.monotonic() - started)
        result_url = status["resultUrl"]["jsonUrl"]
        self._allow_result(result_url)
        logger.info(
            "VLM result download started: job=%s host=%s",
            job,
            urlsplit(result_url).hostname or "",
        )
        with requests.Session() as download:
            download.trust_env = False
            result = read(download, "GET", result_url, _MAX_RESULT)
        logger.info(
            "VLM result downloaded: job=%s bytes=%d elapsed=%.2fs",
            job,
            len(result),
            time.monotonic() - started,
        )
        return _decode_result(result)
