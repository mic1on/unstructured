"""Resolve uncertain body pictures against a tagged, local rendering of the original DOCX."""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import sys
import zipfile
from collections import Counter
from ctypes.util import find_library
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from docx.oxml.ns import qn
from lxml import etree

_MAX_EXPANDED = 128 * 1024**2
_MAX_PICTURES = 512
_OFFICE_RESTART = 81
_FIELDS = {"PAGE", "NUMPAGES", "PAGEREF", "REF", "TOC", "SEQ", "HYPERLINK"}
_TABLE_FORMULA = re.compile(
    r"=\w+\((?:above|below|left|right)\)(?:\s+\\[#*].*)?", re.IGNORECASE | re.DOTALL
)
_FILTER = 'pdf:writer_pdf_Export:{"UseTaggedPDF":{"type":"boolean","value":"true"}}'
_IMAGE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
_BLIP = "*/" + "/".join(
    qn(tag) for tag in ("a:graphic", "a:graphicData", "pic:pic", "pic:blipFill", "a:blip")
)


class TaggedPictures(dict):
    def __init__(self, tokens: dict[str, str], overflow: set[str]):
        super().__init__(tokens)
        self.overflow = frozenset(overflow)


def picture_id(drawing) -> str | None:
    if len(drawing) != 1 or drawing[0].tag not in (qn("wp:inline"), qn("wp:anchor")):
        return None
    props = drawing[0].findall(qn("wp:docPr"))
    return props[0].get("id") if len(props) == 1 else None


def _embedded_ids(archive, parser) -> set[str]:
    name = "word/_rels/document.xml.rels"
    if name not in archive.namelist():
        return set()
    rels = etree.fromstring(archive.read(name), parser)
    duplicates = Counter(rel.get("Id") for rel in rels)
    members = set(archive.namelist())
    return {
        rel.get("Id")
        for rel in rels
        if rel.get("Id")
        and duplicates[rel.get("Id")] == 1
        and rel.get("TargetMode", "Internal") == "Internal"
        and rel.get("Type") == _IMAGE_REL
        and posixpath.normpath(posixpath.join("word", unquote(rel.get("Target", "")))).lstrip("/")
        in members
    }


def _safe_xml(name: str, root) -> bool:
    if root.getroottree().docinfo.doctype:
        return False
    if name.endswith(".rels"):
        for node in root:
            target = node.get("Target", "")
            if node.get("TargetMode") == "External":
                if not node.get("Type", "").endswith("/hyperlink") or not target.startswith(
                    ("https://", "http://", "mailto:")
                ):
                    return False
            elif re.search(r"[:\\]|^//", target):
                return False
        return True
    if not name.startswith("word/"):
        return True
    if root.xpath(
        "//*[local-name()='object' or local-name()='altChunk' or local-name()='control' or "
        "local-name()='subDoc' or local-name()='oleObject'] | //@*[local-name()='src' or "
        "local-name()='href' or local-name()='link']"
    ):
        return False
    for field in root.iter(qn("w:instrText"), qn("w:fldSimple")):
        instruction = (field.get(qn("w:instr")) or field.text or "").strip()
        if not instruction or not (
            instruction.split()[0].upper() in _FIELDS or _TABLE_FORMULA.fullmatch(instruction)
        ):
            return False
    return True


def _tagged_copy(data: bytes, destination: Path) -> TaggedPictures:
    """Change only nonvisual alt text; leave geometry, overlays, relationships and flow intact."""
    prefix = secrets.token_hex(16)
    tokens = {}
    overflow = set()
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if (
            len(entries) > 4096
            or len(set(archive.namelist())) != len(entries)
            or sum(entry.file_size for entry in entries) > _MAX_EXPANDED
        ):
            raise ValueError
        embedded = _embedded_ids(archive, parser)
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as output:
            for entry in entries:
                name = entry.filename
                if entry.is_dir():
                    continue
                if (
                    ".." in name.split("/")
                    or name.startswith("/")
                    or "\\" in name
                    or not name.lower().endswith(
                        (".xml", ".rels", ".png", ".jpeg", ".jpg", ".gif", ".bmp", ".tif", ".tiff")
                    )
                ):
                    raise ValueError
                content = archive.read(entry)
                if name.endswith((".xml", ".rels")):
                    root = etree.fromstring(content, parser)
                    if not _safe_xml(name, root):
                        raise ValueError
                    if name == "word/document.xml":
                        ids = Counter(prop.get("id") for prop in root.iter(qn("wp:docPr")))
                        for drawing in root.iter(qn("w:drawing")):
                            identifier = picture_id(drawing)
                            blips = drawing.findall(_BLIP)
                            if (
                                not identifier
                                or ids[identifier] != 1
                                or len(blips) != 1
                                or blips[0].get(qn("r:embed")) not in embedded
                            ):
                                continue
                            if len(tokens) >= _MAX_PICTURES:
                                overflow.add(identifier)
                                continue
                            token = f"{prefix}-{len(tokens)}"
                            tokens[token] = identifier
                            prop = drawing[0].find(qn("wp:docPr"))
                            prop.set("descr", token)
                            prop.attrib.pop("title", None)
                        content = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
                output.writestr(name, content)
    return TaggedPictures(tokens, overflow)


def _offline_command(work: Path) -> list[str] | None:
    """Do not launch an Office renderer with network access, even for an embedded-only file."""
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        return [
            "/usr/bin/sandbox-exec",
            "-p",
            "(version 1)(allow default)(deny network-outbound (remote ip))",
        ]
    if sys.platform.startswith("linux"):
        if find_library("seccomp"):
            return [sys.executable, "-I", str(Path(__file__).with_name("_office_offline.py"))]
        if bwrap := shutil.which("bwrap"):
            return [
                bwrap,
                "--die-with-parent",
                "--unshare-net",
                "--ro-bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--bind",
                str(work),
                str(work),
            ]
    return None


def _write_profile(work: Path) -> Path:
    profile = work / "profile"
    user = profile / "user"
    user.mkdir(parents=True)
    (user / "registrymodifications.xcu").write_text(
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        "</item></oor:items>",
        encoding="utf-8",
    )
    return profile


class RenderedWordPictures:
    def __init__(self, data: bytes):
        self.images: dict[str, tuple[bytes, int]] = {}
        self.reason = "picture_not_isolated"
        self.reasons: dict[str, str] = {}
        try:
            with TemporaryDirectory() as directory:
                work = Path(directory).resolve()
                command = _offline_command(work)
                office = shutil.which("soffice")
                if not office or command is None:
                    self.reason = "offline_renderer_unavailable"
                    return
                source = work / "input.docx"
                try:
                    tokens = _tagged_copy(data, source)
                except (ValueError, zipfile.BadZipFile, etree.XMLSyntaxError):
                    self.reason = "unsupported_render_input"
                    return
                if not tokens:
                    return
                self.reasons.update(dict.fromkeys(tokens.overflow, "render_picture_limit_exceeded"))
                env = {
                    key: os.environ[key]
                    for key in ("PATH", "LANG", "LC_ALL", "FONTCONFIG_FILE", "FONTCONFIG_PATH")
                    if key in os.environ
                }
                env.update(HOME=directory, TMPDIR=directory, SAL_DISABLEMACROS="1")
                profile = _write_profile(work)
                for _ in range(2):
                    process = subprocess.run(
                        [
                            *command,
                            office,
                            f"-env:UserInstallation={profile.as_uri()}",
                            "--headless",
                            "--norestore",
                            "--convert-to",
                            _FILTER,
                            "--outdir",
                            directory,
                            str(source),
                        ],
                        cwd=work,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=75,
                    )
                    if process.returncode != _OFFICE_RESTART:
                        break
                process.check_returncode()
                if (work / "input.pdf").stat().st_size > _MAX_EXPANDED:
                    raise ValueError
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "unstructured.partition.pdf_image.vlm_word_pixels",
                        directory,
                    ],
                    input=json.dumps(list(tokens)).encode(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=True,
                )
                for token, result in json.loads(completed.stdout).items():
                    identifier = tokens[token]
                    if isinstance(result, str):
                        self.reasons[identifier] = result
                    else:
                        self.images[identifier] = ((work / token).read_bytes(), result)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            self.images.clear()
            self.reason = "local_render_failed"
