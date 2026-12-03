import json
import logging
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from unstructured.vlm import PaddleJobs, VLMConfigurationError, VLMRequest, VLMServiceError
from unstructured.vlm.paddle import _decode_result


@contextmanager
def jobs_server(*, states=("running", "done"), result_url=None, lines=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.command, self.path, self.headers, body))
            self.send(b'{"data":{"jobId":"one"}}')

        def do_GET(self):
            requests.append((self.command, self.path, self.headers, None))
            if self.path == "/result":
                self.send(
                    lines or b'{"result":{"layoutParsingResults":[{"markdown":{"text":"ok"}}]}}'
                )
                return
            polls = sum(req[1] == "/jobs/one" for req in requests)
            state = states[min(polls, len(states)) - 1]
            self.send(
                json.dumps(
                    {
                        "data": {
                            "state": state,
                            "resultUrl": {"jsonUrl": result_url or f"{url}/result"},
                        }
                    }
                ).encode()
            )

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"{url}/jobs", requests
        finally:
            server.shutdown()
            thread.join()


def test_jobs_submits_once_and_never_sends_token_to_result_download():
    with jobs_server() as (endpoint, calls):
        provider = PaddleJobs(endpoint=endpoint, token="test-only", poll_interval=0.001)
        blocks = provider.recognize(VLMRequest("document", "application/pdf", b"sample-input"))
    assert [block.text for block in blocks] == ["ok"]
    assert [call[:2] for call in calls] == [
        ("POST", "/jobs"),
        ("GET", "/jobs/one"),
        ("GET", "/jobs/one"),
        ("GET", "/result"),
    ]
    assert b"sample-input" in calls[0][3]
    assert b'name="optionalPayload"' in calls[0][3]
    assert calls[0][2]["Authorization"] == "Bearer test-only"
    assert "Authorization" not in calls[-1][2]
    assert "test-only" not in repr(provider)
    assert "test-only" not in json.dumps(provider.identity)


def test_official_job_results_follow_controlled_storage_bucket_names():
    provider = PaddleJobs(token="test-only")
    provider._allow_result(
        "https://paddleocr-store-9.bj.bcebos.com/job/result.json?authorization=test-only"
    )
    with pytest.raises(VLMServiceError):
        provider._allow_result("https://paddleocr-store.evil.example/job/result.json")


@pytest.mark.parametrize(
    ("states", "result"),
    [(("done",), "http://localhost:9/not-allowed"), (("failed",), None), (("running",), None)],
)
def test_bad_status_result_host_and_deadline_never_resubmit(states, result):
    with jobs_server(states=states, result_url=result) as (endpoint, calls):
        provider = PaddleJobs(endpoint=endpoint, poll_interval=0.02, timeout=0.1)
        with pytest.raises(VLMServiceError):
            provider.recognize(VLMRequest("image", "image/png", b"sample"))
    assert sum(call[0] == "POST" for call in calls) == 1
    assert all(call[1] in ("/jobs", "/jobs/one") for call in calls)


def test_layout_is_preserved_and_generated_image_descriptions_are_not_text():
    pages = [
        {
            "prunedResult": {
                "parsing_res_list": [
                    {"block_label": "doc_title", "block_content": "Title"},
                    {"block_label": "table", "block_content": "<table><tr><td>A</td></tr></table>"},
                    {"block_label": "formula", "block_content": "x+y"},
                ]
            }
        },
        {
            "prunedResult": {
                "parsing_res_list": [{"block_label": "image", "block_content": "image"}]
            },
            "markdown": {"text": "![image](path)"},
        },
        {"markdown": {"text": "**plain Markdown**"}},
    ]
    blocks = _decode_result(
        b"\n".join(
            json.dumps({"result": {"layoutParsingResults": [page]}}).encode() for page in pages
        )
    )
    assert [(block.kind, block.page, block.text) for block in blocks] == [
        ("Title", 1, "Title"),
        ("Table", 1, "A"),
        ("Formula", 1, "x+y"),
        ("Image", 2, ""),
        ("Text", 3, "**plain Markdown**"),
    ]
    assert blocks[1].text_as_html == "<table><tr><td>A</td></tr></table>"


def test_blank_result_is_not_a_malformed_response():
    assert (
        _decode_result(
            b'{"result":{"layoutParsingResults":[{"prunedResult":{"parsing_res_list":[]}}]}}'
        )[0].kind
        == "Image"
    )
    for invalid in (b"", b"{}", b'{"result":{"layoutParsingResults":[{}]}}'):
        with pytest.raises((ValueError, KeyError)):
            _decode_result(invalid)


def test_readable_chart_and_seal_text_survive_without_figure_resources_or_captions():
    blocks = [
        {"block_label": "chart", "block_content": "Quarter 1: 21; Quarter 2: 26"},
        {"block_label": "seal", "block_content": "APPROVED"},
        {"block_label": "chart", "block_content": '<img src="figure.jpg">'},
    ]
    pages = [
        {"prunedResult": {"parsing_res_list": blocks}},
        {"markdown": {"text": "![photo](photo.png)"}},
    ]
    result = _decode_result(json.dumps({"result": {"layoutParsingResults": pages}}).encode())
    assert [block.text for block in result] == ["Quarter 1: 21; Quarter 2: 26", "APPROVED", ""]
    assert result[-1].kind == "Image"


def test_official_endpoint_requires_explicit_configuration(monkeypatch):
    monkeypatch.delenv("UNSTRUCTURED_VLM_ENDPOINT", raising=False)
    monkeypatch.delenv("UNSTRUCTURED_VLM_TOKEN", raising=False)
    with pytest.raises(VLMConfigurationError, match="TOKEN"):
        PaddleJobs.from_env()


def test_jobs_logs_http_and_job_progress_without_credentials(caplog):
    caplog.set_level(logging.INFO, logger="unstructured")
    with jobs_server() as (endpoint, _):
        provider = PaddleJobs(endpoint=endpoint, token="test-only", poll_interval=0.001)
        provider.recognize(VLMRequest("image", "image/png", b"sample"))
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "VLM request started: scope=image media_type=image/png bytes=6" in messages
    assert "VLM job submitted: job=one" in messages
    assert "VLM job poll: job=one state=running" in messages
    assert "VLM job poll: job=one state=done" in messages
    assert "VLM job completed: job=one" in messages
    assert "VLM HTTP request: method=POST" in messages
    assert "VLM HTTP request: method=GET" in messages
    assert "VLM result downloaded: job=one" in messages
    assert "test-only" not in messages
    assert "sample" not in messages
