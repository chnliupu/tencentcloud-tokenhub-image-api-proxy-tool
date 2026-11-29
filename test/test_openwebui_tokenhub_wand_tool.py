"""Unit and integration tests for openwebui_tokenhub_wand_tool."""

from __future__ import annotations

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import types
import unittest

if "pydantic" not in sys.modules:
    try:
        import pydantic  # noqa: F401
    except ImportError:
        pydantic_shim = types.ModuleType("pydantic")

        class _FieldInfo:
            def __init__(self, default=None, description: str = "") -> None:
                self.default = default
                self.description = description

        def _field(default=None, description: str = "", **_kwargs):
            return _FieldInfo(default=default, description=description)

        class _BaseModel:
            def __init__(self, **kwargs) -> None:
                for cls in reversed(type(self).__mro__):
                    for name, val in vars(cls).items():
                        if name.startswith("_") or callable(val):
                            continue
                        default_val = (
                            val.default if isinstance(val, _FieldInfo) else val
                        )
                        setattr(self, name, kwargs.get(name, default_val))

        pydantic_shim.BaseModel = _BaseModel  # type: ignore[attr-defined]
        pydantic_shim.Field = _field  # type: ignore[attr-defined]
        sys.modules["pydantic"] = pydantic_shim

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import openwebui_tokenhub_wand_tool as tool_mod

SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class _MockState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.vega_polls: dict[str, int] = {}


class _MockTokenHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> _MockState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, mime: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.state.requests.append(
            {"method": "GET", "path": self.path, "body": None}
        )
        if self.path == "/assets/tool.png":
            self._send_bytes(200, "image/png", SAMPLE_PNG)
            return
        if self.path.startswith("/v1/wand/vega-images/tasks/"):
            task_id = self.path.rsplit("/", 1)[-1]
            count = self.state.vega_polls.get(task_id, 0) + 1
            self.state.vega_polls[task_id] = count
            if count == 1:
                self._send_json(
                    200, {"code": 0, "data": {"task_id": task_id, "status": "running"}}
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
                            "result": {"image_url": f"{base}/assets/tool.png"},
                        },
                    },
                )
            return
        self._send_json(404, {"message": "Not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw.decode("utf-8")) if raw else {}
        self.state.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            }
        )
        base = f"http://127.0.0.1:{self.server.server_port}"
        if self.path == "/v1/wand/hunyuan-image/v35-generation":
            self._send_json(
                200,
                {
                    "id": "hy35-tool-1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "image": {
                                    "type": "image",
                                    "image": {"url": f"{base}/assets/tool.png"},
                                }
                            },
                        }
                    ],
                },
            )
            return
        if self.path in {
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
                            "url": f"{base}/assets/tool.png",
                            "revised_prompt": f"refined: {body.get('prompt', '')}",
                        }
                    ],
                },
            )
            return
        if self.path == "/v1/wand/vega-images/tasks":
            self._send_json(
                201, {"code": 0, "data": {"task_id": "vega-tool-1", "status": "created"}}
            )
            return
        self._send_json(404, {"message": f"Unexpected path: {self.path}"})


class WandToolTests(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: threading.Thread
    base_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockTokenHubHandler)
        cls.server.state = _MockState()  # type: ignore[attr-defined]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        state: _MockState = self.server.state  # type: ignore[attr-defined]
        state.requests.clear()
        state.vega_polls.clear()

    def _new_tools(
        self, display_mode: str = "markdown", return_base64: bool = False
    ) -> tool_mod.Tools:
        tools = tool_mod.Tools()
        tools.valves.TENCENT_API_KEY = "sk-tool-key"
        tools.valves.TENCENT_BASE_URL = self.base_url
        tools.valves.DISPLAY_MODE = display_mode
        tools.valves.RETURN_BASE64 = return_base64
        tools.valves.POLL_INTERVAL = 0.02
        tools.valves.POLL_TIMEOUT = 2.0
        return tools

    def test_generate_image_markdown_and_files_modes(self) -> None:
        tools = self._new_tools(display_mode="markdown")
        events: list[dict] = []

        async def _emitter(ev: dict) -> None:
            events.append(ev)

        res = asyncio.run(
            tools.generate_image(
                prompt="a misty pine forest",
                model="hy-image-v3.5-preview",
                size="2048x2048",
                seed=11,
                __event_emitter__=_emitter,
            )
        )
        self.assertIn("Successfully generated 1 image(s)", res)
        self.assertIn(f"![Generated Image]({self.base_url}/assets/tool.png)", res)
        self.assertFalse(any(e["type"] == "message" for e in events))
        self.assertTrue(any(e["type"] == "status" and e["data"]["done"] for e in events))

        state: _MockState = self.server.state  # type: ignore[attr-defined]
        self.assertEqual(state.requests[0]["path"], "/v1/wand/hunyuan-image/v35-generation")
        self.assertEqual(state.requests[0]["body"]["size"], "2048x2048")
        self.assertEqual(state.requests[0]["body"]["seed"], 11)

        # files mode
        tools_files = self._new_tools(display_mode="files")
        events_files: list[dict] = []

        async def _emitter_files(ev: dict) -> None:
            events_files.append(ev)

        res_files = asyncio.run(
            tools_files.generate_image(
                prompt="golden sunset",
                model="seedream-image-v5.0-flash",
                __event_emitter__=_emitter_files,
            )
        )
        self.assertIn("Revised prompt: refined: golden sunset", res_files)
        self.assertIn(f"{self.base_url}/assets/tool.png", res_files)
        file_events = [e for e in events_files if e["type"] == "files"]
        self.assertEqual(len(file_events), 1)
        self.assertEqual(
            file_events[0]["data"]["files"][0]["url"],
            f"{self.base_url}/assets/tool.png",
        )

        # both mode
        tools_both = self._new_tools(display_mode="both")
        events_both: list[dict] = []

        async def _emitter_both(ev: dict) -> None:
            events_both.append(ev)

        res_both = asyncio.run(
            tools_both.generate_image(
                prompt="snowy peak",
                model="hy-image-v3.5-preview",
                __event_emitter__=_emitter_both,
            )
        )
        self.assertIn(f"![Generated Image]({self.base_url}/assets/tool.png)", res_both)
        self.assertEqual(len([e for e in events_both if e["type"] == "files"]), 1)

    def test_edit_image_from_uploaded_and_assistant_history(self) -> None:
        tools = self._new_tools()
        events: list[dict] = []

        async def _emitter(ev: dict) -> None:
            events.append(ev)

        # Uploaded image_url in user message -> MiniMax /edits
        messages_upload = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "add sunglasses"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAAA"},
                    },
                ],
            }
        ]
        res = asyncio.run(
            tools.edit_image(
                prompt="add sunglasses",
                model="minimax-image-h3",
                __messages__=messages_upload,
                __event_emitter__=_emitter,
            )
        )
        self.assertIn("Successfully edited 1 image(s)", res)
        state: _MockState = self.server.state  # type: ignore[attr-defined]
        self.assertEqual(state.requests[0]["path"], "/v1/wand/minimax-image/edits")
        self.assertEqual(
            state.requests[0]["body"]["images"],
            [{"image_url": "data:image/png;base64,AAAA"}],
        )

        # Previous assistant Markdown image -> Seedream /si-image/generation
        state.requests.clear()
        messages_prev_md = [
            {"role": "user", "content": "draw a cat"},
            {
                "role": "assistant",
                "content": f"![Generated Image]({self.base_url}/assets/tool.png)",
            },
            {"role": "user", "content": "make it watercolor"},
        ]
        asyncio.run(
            tools.edit_image(
                prompt="make it watercolor",
                model="seedream-image-v5.0-flash",
                __messages__=messages_prev_md,
                __event_emitter__=_emitter,
            )
        )
        self.assertEqual(state.requests[0]["path"], "/v1/wand/si-image/generation")
        self.assertEqual(
            state.requests[0]["body"]["images"],
            [f"{self.base_url}/assets/tool.png"],
        )

    def test_vega_and_return_base64_and_errors(self) -> None:
        tools = self._new_tools(return_base64=True)
        events: list[dict] = []

        async def _emitter(ev: dict) -> None:
            events.append(ev)

        res = asyncio.run(
            tools.generate_image(
                prompt="mars base",
                model="wand-vega-image-flash",
                __event_emitter__=_emitter,
            )
        )
        self.assertIn("Successfully generated 1 image(s)", res)
        self.assertNotIn("data:image/png;base64,", res)
        expected_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
        file_events = [e for e in events if e["type"] == "files"]
        self.assertEqual(len(file_events), 1)
        self.assertIn(
            f"data:image/png;base64,{expected_b64}",
            file_events[0]["data"]["files"][0]["url"],
        )

        # Missing source image for edit_image
        no_img_res = asyncio.run(
            tools.edit_image(
                prompt="change color",
                __messages__=[{"role": "user", "content": "change color"}],
            )
        )
        self.assertIn("No source image found", no_img_res)

        # Missing API key
        tools.valves.TENCENT_API_KEY = ""
        no_key_res = asyncio.run(tools.generate_image(prompt="cat"))
        self.assertIn("TENCENT_API_KEY", no_key_res)

    def test_save_to_openwebui_files_and_edit_readback(self) -> None:
        saved_records: dict[str, types.SimpleNamespace] = {}

        with tempfile.TemporaryDirectory() as tmpdir:
            open_webui_pkg = types.ModuleType("open_webui")
            storage_pkg = types.ModuleType("open_webui.storage")
            provider_mod = types.ModuleType("open_webui.storage.provider")
            models_pkg = types.ModuleType("open_webui.models")
            files_mod = types.ModuleType("open_webui.models.files")

            class _FakeStorage:
                @staticmethod
                def upload_file(file_obj, filename: str):
                    data = file_obj.read()
                    dest = os.path.join(tmpdir, filename)
                    with open(dest, "wb") as f:
                        f.write(data)
                    return data, dest

                @staticmethod
                def get_file(path: str) -> str:
                    return path

            class _FakeFileForm:
                def __init__(self, **kwargs) -> None:
                    self.__dict__.update(kwargs)

            class _FakeFiles:
                @staticmethod
                def insert_new_file(user_id: str, form: _FakeFileForm):
                    rec = types.SimpleNamespace(
                        id=form.id,
                        user_id=user_id,
                        filename=form.filename,
                        path=form.path,
                        meta=form.meta,
                    )
                    saved_records[form.id] = rec
                    return rec

                @staticmethod
                def get_file_by_id(file_id: str):
                    return saved_records.get(file_id)

            provider_mod.Storage = _FakeStorage  # type: ignore[attr-defined]
            files_mod.Files = _FakeFiles  # type: ignore[attr-defined]
            files_mod.FileForm = _FakeFileForm  # type: ignore[attr-defined]

            patched = {
                "open_webui": open_webui_pkg,
                "open_webui.storage": storage_pkg,
                "open_webui.storage.provider": provider_mod,
                "open_webui.models": models_pkg,
                "open_webui.models.files": files_mod,
            }
            previous = {k: sys.modules.get(k) for k in patched}
            sys.modules.update(patched)
            try:
                tools = self._new_tools(display_mode="markdown", return_base64=True)
                tools.valves.SAVE_TO_OPENWEBUI_FILES = True

                gen_res = asyncio.run(
                    tools.generate_image(
                        prompt="snowy mountain",
                        model="hy-image-v3.5-preview",
                        __user__={"id": "user-123"},
                    )
                )
                match = re.search(
                    r"!\[Generated Image\]\((/api/v1/files/([0-9a-f-]+)/content)\)",
                    gen_res,
                )
                self.assertIsNotNone(match, gen_res)
                assert match is not None
                local_url, file_id = match.group(1), match.group(2)
                self.assertIn(file_id, saved_records)
                self.assertEqual(saved_records[file_id].user_id, "user-123")

                # Follow-up edit_image using the saved /api/v1/files/<id>/content URL
                state: _MockState = self.server.state  # type: ignore[attr-defined]
                state.requests.clear()
                edit_res = asyncio.run(
                    tools.edit_image(
                        prompt="add aurora in sky",
                        model="seedream-image-v5.0-flash",
                        __user__={"id": "user-123"},
                        __messages__=[
                            {"role": "assistant", "content": f"![Generated Image]({local_url})"},
                            {"role": "user", "content": "add aurora in sky"},
                        ],
                    )
                )
                self.assertIn("Successfully edited 1 image(s)", edit_res)
                expected_uri = (
                    "data:image/png;base64,"
                    + base64.b64encode(SAMPLE_PNG).decode("ascii")
                )
                self.assertEqual(
                    state.requests[0]["body"]["images"], [expected_uri]
                )
            finally:
                for k, old in previous.items():
                    if old is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = old


if __name__ == "__main__":
    unittest.main()
