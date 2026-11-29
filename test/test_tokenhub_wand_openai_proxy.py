"""Unit and integration tests for tokenhub_wand_openai_proxy."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import tokenhub_wand_openai_proxy as proxy

# 1x1 transparent PNG bytes
SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _encode_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, str, bytes]],
    boundary: str = "----TestBoundary7MA4YWxkTrZu0gW",
) -> tuple[str, bytes]:
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, filename, mime, data in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


class _MockUpstreamState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.vega_polls: dict[str, int] = {}
        self.force_error_path: str | None = None


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> _MockUpstreamState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, body: dict) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_bytes(self, status: int, mime: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.state.requests.append(
            {
                "method": "GET",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": None,
            }
        )
        if self.path == "/assets/sample.png":
            self._send_bytes(200, "image/png", SAMPLE_PNG)
            return
        if self.path.startswith("/v1/wand/vega-images/tasks/"):
            task_id = self.path.rsplit("/", 1)[-1]
            count = self.state.vega_polls.get(task_id, 0) + 1
            self.state.vega_polls[task_id] = count
            if count == 1:
                self._send_json(
                    200,
                    {
                        "code": 0,
                        "data": {"task_id": task_id, "status": "running"},
                    },
                )
            else:
                base = f"http://127.0.0.1:{self.server.server_port}"
                self._send_json(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "task_id": task_id,
                            "status": "completed",
                            "result": {"image_url": f"{base}/assets/sample.png"},
                        },
                    },
                )
            return
        self._send_json(404, {"message": "Not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        self.state.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": parsed,
            }
        )
        if self.state.force_error_path == self.path:
            self._send_json(500, {"error": {"message": "Simulated upstream failure"}})
            return

        base = f"http://127.0.0.1:{self.server.server_port}"
        if self.path == "/v1/wand/hunyuan-image/v35-generation":
            self._send_json(
                200,
                {
                    "id": "wand-hy35-1",
                    "object": "image.chat.completion.chunk",
                    "created": 1785125529,
                    "model": "HY-Image-3.5-Preview",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": None,
                                "image": {
                                    "type": "image",
                                    "image": {
                                        "url": f"{base}/assets/sample.png",
                                        "width": 1024,
                                        "height": 1024,
                                    },
                                },
                            },
                            "finish_reason": None,
                        }
                    ],
                },
            )
            return

        if self.path in {
            "/v1/wand/hunyuan-image/v3-generation",
            "/v1/wand/si-image/generation",
            "/v1/wand/minimax-image/generation",
            "/v1/wand/minimax-image/edits",
        }:
            self._send_json(
                200,
                {
                    "created": 1792308678,
                    "data": [
                        {
                            "url": f"{base}/assets/sample.png",
                            "revised_prompt": f"revised:{parsed.get('prompt', '')}",
                        }
                    ],
                },
            )
            return

        if self.path == "/v1/wand/vega-images/tasks":
            self._send_json(
                201,
                {
                    "code": 0,
                    "data": {"task_id": "vega-task-123", "status": "created"},
                },
            )
            return

        self._send_json(404, {"message": f"Unexpected path: {self.path}"})


class UnitHelpersTest(unittest.TestCase):
    def test_normalize_upstream_base(self) -> None:
        self.assertEqual(
            proxy.normalize_upstream_base("https://tokenhub-intl.tencentcloudmaas.com/v1/"),
            "https://tokenhub-intl.tencentcloudmaas.com",
        )
        self.assertEqual(
            proxy.normalize_upstream_base("https://tokenhub.tencentmaas.com/"),
            "https://tokenhub.tencentmaas.com",
        )

    def test_normalize_size(self) -> None:
        self.assertIsNone(proxy.normalize_size(None))
        self.assertIsNone(proxy.normalize_size(""))
        self.assertIsNone(proxy.normalize_size("auto"))
        self.assertIsNone(proxy.normalize_size("AUTO"))
        self.assertEqual(proxy.normalize_size("1024x1024"), "1024x1024")

    def test_resolve_adapter(self) -> None:
        self.assertEqual(proxy.resolve_adapter("hy-image-v3.5-preview")[1].name, "hy35")
        self.assertEqual(proxy.resolve_adapter("conn-id:hy-image-v3")[1].name, "hy30")
        self.assertEqual(
            proxy.resolve_adapter("seedream-image-v5.0-flash")[1].name, "seedream"
        )
        self.assertEqual(proxy.resolve_adapter("minimax-image-h3")[1].name, "minimax")
        self.assertEqual(
            proxy.resolve_adapter("wand-vega-image-flash")[1].name, "wand_vega"
        )
        with self.assertRaises(proxy.ProxyError) as ctx:
            proxy.resolve_adapter("unknown-model-xyz")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_parse_multipart_form_data(self) -> None:
        ct, body = _encode_multipart(
            fields=[("model", "seedream-image-v5.0-flash"), ("prompt", "add hat")],
            files=[("image", "cat.png", "image/png", SAMPLE_PNG)],
        )
        fields, images = proxy.parse_multipart_form_data(ct, body)
        self.assertEqual(fields["model"], "seedream-image-v5.0-flash")
        self.assertEqual(fields["prompt"], "add hat")
        self.assertEqual(len(images), 1)
        expected_uri = "data:image/png;base64," + base64.b64encode(SAMPLE_PNG).decode("ascii")
        self.assertEqual(images[0], expected_uri)


class ProxyEndToEndTest(unittest.TestCase):
    upstream_server: ThreadingHTTPServer
    upstream_thread: threading.Thread
    proxy_server: proxy.WandProxyHTTPServer
    proxy_thread: threading.Thread
    upstream_url: str
    proxy_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.upstream_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        cls.upstream_server.state = _MockUpstreamState()  # type: ignore[attr-defined]
        cls.upstream_thread = threading.Thread(
            target=cls.upstream_server.serve_forever, daemon=True
        )
        cls.upstream_thread.start()
        cls.upstream_url = f"http://127.0.0.1:{cls.upstream_server.server_port}"

        config = proxy.ProxyConfig(
            host="127.0.0.1",
            port=0,
            upstream_base=cls.upstream_url,
            default_api_key="sk-fallback-key",
            timeout=10.0,
            poll_interval=0.02,
            poll_timeout=2.0,
        )
        cls.proxy_server = proxy.create_server(config)
        cls.proxy_thread = threading.Thread(
            target=cls.proxy_server.serve_forever, daemon=True
        )
        cls.proxy_thread.start()
        cls.proxy_url = f"http://127.0.0.1:{cls.proxy_server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.proxy_server.shutdown()
        cls.proxy_server.server_close()
        cls.upstream_server.shutdown()
        cls.upstream_server.server_close()

    def setUp(self) -> None:
        state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
        state.requests.clear()
        state.vega_polls.clear()
        state.force_error_path = None

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = Request(
            f"{self.proxy_url}{path}", data=data, headers=req_headers, method=method
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _http_raw(
        self,
        path: str,
        content_type: str,
        body: bytes,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = {"Content-Type": content_type}
        if headers:
            req_headers.update(headers)
        req = Request(
            f"{self.proxy_url}{path}", data=body, headers=req_headers, method="POST"
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_and_models(self) -> None:
        status, health = self._http_json("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, models = self._http_json("GET", "/v1/models")
        self.assertEqual(status, 200)
        ids = {item["id"] for item in models["data"]}
        self.assertIn("hy-image-v3.5-preview", ids)
        self.assertIn("seedream-image-v5.0-flash", ids)
        self.assertIn("minimax-image-h3", ids)

    def test_hy35_generation_and_multi_n(self) -> None:
        status, resp = self._http_json(
            "POST",
            "/v1/images/generations",
            body={
                "model": "hy-image-v3.5-preview",
                "prompt": "an orange cat",
                "size": "auto",
                "n": 2,
            },
            headers={"Authorization": "Bearer sk-client-key"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(resp["data"]), 2)
        self.assertEqual(resp["data"][0]["url"], f"{self.upstream_url}/assets/sample.png")

        state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
        self.assertEqual(len(state.requests), 2)
        sent = state.requests[0]
        self.assertEqual(sent["path"], "/v1/wand/hunyuan-image/v35-generation")
        self.assertEqual(sent["auth"], "Bearer sk-client-key")
        self.assertNotIn("size", sent["body"])
        self.assertEqual(
            sent["body"]["messages"],
            [{"role": "user", "content": [{"type": "text", "text": "an orange cat"}]}],
        )

    def test_hy30_seedream_minimax_generation(self) -> None:
        for model, expected_path in (
            ("hy-image-v3", "/v1/wand/hunyuan-image/v3-generation"),
            ("seedream-image-v5.0-flash", "/v1/wand/si-image/generation"),
            ("minimax-image-h3", "/v1/wand/minimax-image/generation"),
        ):
            self.setUp()
            status, resp = self._http_json(
                "POST",
                "/v1/images/generations",
                body={"model": model, "prompt": "a mountain lake", "size": "1024x1024"},
            )
            self.assertEqual(status, 200, model)
            self.assertEqual(resp["data"][0]["url"], f"{self.upstream_url}/assets/sample.png")
            state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
            self.assertEqual(state.requests[0]["path"], expected_path)
            self.assertEqual(state.requests[0]["auth"], "Bearer sk-fallback-key")
            self.assertEqual(state.requests[0]["body"]["size"], "1024x1024")

    def test_wand_vega_async_polling(self) -> None:
        status, resp = self._http_json(
            "POST",
            "/v1/images/generations",
            body={"model": "wand-vega-image-flash", "prompt": "cyberpunk city"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp["data"][0]["url"], f"{self.upstream_url}/assets/sample.png")
        state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
        paths = [r["path"] for r in state.requests]
        self.assertEqual(
            paths,
            [
                "/v1/wand/vega-images/tasks",
                "/v1/wand/vega-images/tasks/vega-task-123",
                "/v1/wand/vega-images/tasks/vega-task-123",
            ],
        )

    def test_multipart_edits_hy35_seedream_minimax(self) -> None:
        expected_uri = "data:image/png;base64," + base64.b64encode(SAMPLE_PNG).decode("ascii")

        # Hy-Image-3.5 edit
        ct, body = _encode_multipart(
            fields=[("model", "hy-image-v3.5-preview"), ("prompt", "make it snowy")],
            files=[("image", "cat.png", "image/png", SAMPLE_PNG)],
        )
        status, resp = self._http_raw("/v1/images/edits", ct, body)
        self.assertEqual(status, 200)
        self.assertEqual(resp["data"][0]["url"], f"{self.upstream_url}/assets/sample.png")
        state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
        self.assertEqual(state.requests[0]["path"], "/v1/wand/hunyuan-image/v35-generation")
        self.assertEqual(
            state.requests[0]["body"]["messages"][0]["content"],
            [
                {"type": "image_url", "image_url": {"url": expected_uri}},
                {"type": "text", "text": "make it snowy"},
            ],
        )

        # Seedream edit
        self.setUp()
        ct, body = _encode_multipart(
            fields=[("model", "seedream-image-v5.0-flash"), ("prompt", "watercolor")],
            files=[("image", "cat.png", "image/png", SAMPLE_PNG)],
        )
        status, resp = self._http_raw("/v1/images/edits", ct, body)
        self.assertEqual(status, 200)
        self.assertEqual(state.requests[0]["path"], "/v1/wand/si-image/generation")
        self.assertEqual(state.requests[0]["body"]["images"], [expected_uri])

        # MiniMax edit
        self.setUp()
        ct, body = _encode_multipart(
            fields=[("model", "minimax-image-h3"), ("prompt", "add sunglasses")],
            files=[("image", "cat.png", "image/png", SAMPLE_PNG)],
        )
        status, resp = self._http_raw("/v1/images/edits", ct, body)
        self.assertEqual(status, 200)
        self.assertEqual(state.requests[0]["path"], "/v1/wand/minimax-image/edits")
        self.assertEqual(
            state.requests[0]["body"]["images"], [{"image_url": expected_uri}]
        )

    def test_b64_json_conversion(self) -> None:
        status, resp = self._http_json(
            "POST",
            "/v1/images/generations",
            body={
                "model": "hy-image-v3.5-preview",
                "prompt": "sunflower",
                "response_format": "b64_json",
            },
        )
        self.assertEqual(status, 200)
        self.assertNotIn("url", resp["data"][0])
        self.assertEqual(
            base64.b64decode(resp["data"][0]["b64_json"]),
            SAMPLE_PNG,
        )

    def test_error_mapping(self) -> None:
        status, resp = self._http_json(
            "POST",
            "/v1/images/generations",
            body={"model": "nonexistent-model", "prompt": "test"},
        )
        self.assertEqual(status, 400)
        self.assertIn("error", resp)

        state: _MockUpstreamState = self.upstream_server.state  # type: ignore[attr-defined]
        state.force_error_path = "/v1/wand/minimax-image/generation"
        status, resp = self._http_json(
            "POST",
            "/v1/images/generations",
            body={"model": "minimax-image-h3", "prompt": "test"},
        )
        self.assertEqual(status, 502)
        self.assertIn("Simulated upstream failure", resp["error"]["message"])


if __name__ == "__main__":
    unittest.main()
