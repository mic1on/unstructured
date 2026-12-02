from __future__ import annotations

import json
import os
import re
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from unstructured.vlm.types import VLMBlock


class FileCache:
    """Optional cross-document content cache. No filenames, source coordinates or image data."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)

    def _path(self, key: str) -> Path:
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("Invalid VLM cache key")
        return self.directory / f"{key}.json"

    def get(self, key: str) -> list[VLMBlock] | None:
        path = self._path(key)
        try:
            data = json.loads(path.read_bytes())
            if not isinstance(data, list):
                return None
            return [VLMBlock(**block) for block in data]
        except (FileNotFoundError, TypeError, ValueError):
            return None

    def set(self, key: str, blocks: list[VLMBlock]) -> None:
        path = self._path(key)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=self.directory, mode="w", encoding="utf-8", delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump([asdict(block) for block in blocks], stream, ensure_ascii=False)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
