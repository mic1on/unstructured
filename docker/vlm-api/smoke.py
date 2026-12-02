"""Run inside the derived image with --network none; no credentials or real documents needed."""

import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version

import pikepdf
import requests
from fastapi.testclient import TestClient
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from prepline_general.api.app import app

AUTH_VALUE = secrets.token_hex(8)


class FakeJobs(BaseHTTPRequestHandler):
    uploads = []
    reject = False

    def reply(self, document, status=200):
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/jobs" or self.headers.get("Authorization") != f"Bearer {AUTH_VALUE}":
            return self.reply({}, 403)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        header = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
        parts = BytesParser(policy=policy.default).parsebytes(header + body).iter_parts()
        fields = {part.get_param("name", header="Content-Disposition"): part for part in parts}
        self.uploads.append(fields["file"].get_payload(decode=True))
        if self.reject:
            return self.reply({}, 500)
        self.reply({"data": {"jobId": str(len(self.uploads))}})

    def do_GET(self):
        prefix, job = self.path.strip("/").split("/")
        if prefix == "jobs":
            url = f"http://127.0.0.1:{self.server.server_port}/result/{job}"
            return self.reply({"data": {"state": "done", "resultUrl": {"jsonUrl": url}}})
        if prefix != "result" or self.headers.get("Authorization") is not None:
            return self.reply({}, 403)
        self.reply({"result": {"layoutParsingResults": [{"markdown": {"text": f"reading {job}"}}]}})

    def log_message(self, *args):
        pass


def mixed_pdf():
    source = pikepdf.Pdf.new()
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
    )
    mixed = Image.new("RGB", (36, 24), color="seagreen")
    scan = Image.new("RGB", (200, 200), color="royalblue")
    for bitmap, commands in (
        (None, b"BT /F1 12 Tf 20 140 Td (Native page.) Tj ET"),
        (
            mixed,
            b"BT /F1 12 Tf 20 160 Td (Above.) Tj ET q 36 0 0 24 20 90 cm /Im Do Q "
            b"BT /F1 12 Tf 20 40 Td (Below.) Tj ET",
        ),
        (scan, b"q 200 0 0 200 0 0 cm /Im Do Q"),
    ):
        page = source.add_blank_page(page_size=(200, 200))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        if bitmap:
            stream = source.make_stream(
                bitmap.tobytes(),
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Image,
                Width=bitmap.width,
                Height=bitmap.height,
                ColorSpace=pikepdf.Name.DeviceRGB,
                BitsPerComponent=8,
            )
            page.Resources.XObject = pikepdf.Dictionary(Im=stream)
        page.Contents = source.make_stream(commands)
    output = io.BytesIO()
    source.save(output)
    return output.getvalue(), mixed


def slide_with_image(bitmap):
    data = io.BytesIO()
    bitmap.save(data, format="PNG")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(data.getvalue()), Inches(1), Inches(1))
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


def verify(port):
    base = f"http://127.0.0.1:{port}/general"
    multipart = base + "/v0/general"
    props = requests.get(base + "/openapi.json", timeout=10).json()["components"]["schemas"][
        "Body_partition_parameters"
    ]["properties"]
    assert {"vlm", "vlm_enrich"}.issubset(props["strategy"]["enum"])
    assert "vlm_endpoint" not in props
    assert "vlm_token" not in props
    pdf, bitmap = mixed_pdf()

    def post(name, content, strategy, **fields):
        return requests.post(
            multipart,
            data={"strategy": strategy, **fields},
            files={"files": (name, content)},
            timeout=45,
        )

    ordinary = post("ordinary.txt", b"Existing local API response.", "auto")
    assert ordinary.ok, ordinary.text
    assert "Existing local API response." in ordinary.text
    assert not FakeJobs.uploads
    enriched = post(
        "sample.pdf",
        pdf,
        "vlm_enrich",
        vlm_endpoint="http://invalid.invalid",
        hi_res_model_name="unused-model",
        ocr_languages="eng",
    )
    assert enriched.ok, enriched.text
    assert [(el["text"], el["metadata"]["page_number"]) for el in enriched.json()] == [
        ("Native page.", 1),
        ("Above.", 2),
        ("reading 1", 2),
        ("Below.", 2),
        ("reading 2", 3),
    ]
    assert len(FakeJobs.uploads) == 2
    with Image.open(io.BytesIO(FakeJobs.uploads[0])) as uploaded:
        assert uploaded.size == bitmap.size
        assert uploaded.convert("RGB").tobytes() == bitmap.tobytes()
    deck = slide_with_image(bitmap)
    slides = post("sample.pptx", deck, "vlm_enrich")
    assert slides.ok, slides.text
    assert any(
        el["text"] == "reading 1" and el["metadata"]["page_number"] == 2 for el in slides.json()
    )
    assert len(FakeJobs.uploads) == 2
    standalone = io.BytesIO()
    bitmap.save(standalone, "PNG")
    picture = post("picture.png", standalone.getvalue(), "vlm_enrich")
    assert picture.ok, picture.text
    assert picture.json()[0]["text"] == "reading 1"
    assert len(FakeJobs.uploads) == 2
    whole = post("scan.pdf", pdf, "vlm")
    assert whole.ok, whole.text
    assert whole.json()[0]["text"] == "reading 3"
    assert FakeJobs.uploads[2:] == [pdf]
    assert post("scan-again.pdf", pdf, "vlm").ok
    assert len(FakeJobs.uploads) == 3
    assert post("not-supported.pptx", deck, "vlm").status_code == 400
    assert post("invalid.pdf", pdf, "not-a-strategy").status_code in (400, 422)
    FakeJobs.reject = True
    result = post("failed.pdf", pdf + b"\n", "vlm")
    assert result.status_code == 502, result.text
    assert result.json() == {"detail": "VLM recognition failed"}
    assert FakeJobs.uploads[3:] == [pdf + b"\n"]
    csv = requests.post(
        multipart,
        data={"output_format": "text/csv"},
        files=[("files", ("first.txt", b"One entry.")), ("files", ("second.txt", b"Two entries."))],
        timeout=30,
    )
    assert csv.ok, csv.text
    assert "One entry." in csv.text
    assert "Two entries." in csv.text


@contextmanager
def running_api(port, env):
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "prepline_general.api.app:app", "--port", str(port)],
        env=env,
    )
    try:
        for _ in range(120):
            if server.poll() is not None:
                raise RuntimeError("API failed to start")
            try:
                if requests.get(f"http://127.0.0.1:{port}/healthcheck", timeout=1).ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("API did not become ready")
        yield
    finally:
        server.terminate()
        server.wait(timeout=15)


def main():
    for variable in ("UNSTRUCTURED_VLM_TOKEN", "UNSTRUCTURED_VLM_ENDPOINT"):
        os.environ.pop(variable, None)
    with TestClient(app, raise_server_exceptions=False) as unconfigured:
        response = unconfigured.post(
            "/general/v0/general",
            data={"strategy": "vlm"},
            files={"files": ("no-provider.pdf", mixed_pdf()[0], "application/pdf")},
        )
        assert response.status_code == 503, response.text
        assert response.json() == {"detail": "VLM service is not configured"}
    with tempfile.TemporaryDirectory() as cache, HTTPServer(("127.0.0.1", 0), FakeJobs) as mock:
        threading.Thread(target=mock.serve_forever, daemon=True).start()
        port = 8157
        env = dict(
            os.environ,
            UNSTRUCTURED_VLM_ENDPOINT=f"http://127.0.0.1:{mock.server_port}/jobs",
            UNSTRUCTURED_VLM_TOKEN=AUTH_VALUE,
            UNSTRUCTURED_VLM_CACHE_DIR=cache,
            UNSTRUCTURED_PARALLEL_MODE_ENABLED="true",
            DO_NOT_TRACK="1",
        )
        try:
            with running_api(port, env):
                verify(port)
            before = len(FakeJobs.uploads)
            with running_api(port, env):
                _, bitmap = mixed_pdf()
                picture = io.BytesIO()
                bitmap.save(picture, "PNG")
                response = requests.post(
                    f"http://127.0.0.1:{port}/general/v0/general",
                    files={"files": ("renamed.png", picture.getvalue())},
                    data={"strategy": "vlm_enrich"},
                    timeout=45,
                )
                assert response.ok
                assert response.json()[0]["text"] == "reading 1"
                assert len(FakeJobs.uploads) == before
            print(
                f"PASS: unstructured {version('unstructured')}, both modes, "
                "cross-format and restart cache"
            )
        finally:
            mock.shutdown()


if __name__ == "__main__":
    main()
