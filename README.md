# Tencent Cloud TokenHub Image API Proxy & OpenWebUI Tool

Two self-contained utilities that expose the Tencent Cloud **TokenHub WAND** image
models (Hy-Image, Seedream, MiniMax, WAND-Vega) through familiar interfaces:

| File | What it is | Who it is for |
| --- | --- | --- |
| [`src/tokenhub_wand_openai_proxy.py`](src/tokenhub_wand_openai_proxy.py) | A zero-dependency HTTP server that speaks the **OpenAI Images API** (`/v1/images/generations`, `/v1/images/edits`, `/v1/models`) and translates each request into the matching TokenHub WAND protocol. | Any application that already supports an OpenAI-compatible image endpoint — the OpenAI SDK, OpenWebUI's *OpenAI* image engine, LangChain, n8n, custom scripts… |
| [`src/openwebui_tokenhub_wand_tool.py`](src/openwebui_tokenhub_wand_tool.py) | An **OpenWebUI Tool** (`Tools` class) that lets any chat model call `generate_image` / `edit_image` through TokenHub directly, with Valves, per-user overrides, native function calling and automatic image persistence. | OpenWebUI users who want image generation inside the chat without deploying a proxy. |

Both files were written against the public TokenHub WAND documentation and are
intentionally dependency-light: the proxy uses only the Python standard library,
and the Tool only needs `pydantic`, which ships with OpenWebUI.

> 中文文档：[README.zh-CN.md](README.zh-CN.md)

---

## Table of contents

- [Features](#features)
- [Requirements](#requirements)
- [Repository layout](#repository-layout)
- [Part 1 — OpenAI-compatible image proxy](#part-1--openai-compatible-image-proxy)
  - [Quick start](#quick-start)
  - [Configuration](#configuration)
  - [Endpoints](#endpoints)
  - [Examples](#examples)
  - [Model routing](#model-routing)
  - [Using the proxy from OpenWebUI](#using-the-proxy-from-openwebui)
  - [Error format](#error-format)
- [Part 2 — OpenWebUI Tool](#part-2--openwebui-tool)
  - [Installation](#installation)
  - [Valves](#valves)
  - [User valves](#user-valves)
  - [Tool functions](#tool-functions)
  - [Display modes and image storage](#display-modes-and-image-storage)
  - [Example prompts](#example-prompts)
- [Supported models](#supported-models)
- [Protocol mapping](#protocol-mapping)
- [Tests](#tests)
- [Troubleshooting](#troubleshooting)
- [Security notes](#security-notes)
- [License](#license)

---

## Features

- **OpenAI-compatible surface** — `POST /v1/images/generations`,
  `POST /v1/images/edits` (JSON *or* `multipart/form-data`), `GET /v1/models`,
  `GET /healthz`, plus CORS preflight.
- **Five protocol adapters** — synchronous chat-style, synchronous prompt-style,
  reference-image generation, generation/edit split, and asynchronous
  submit-and-poll task APIs, all hidden behind one model name.
- **Standard response shapes** — `{"created": …, "data": [{"url": …}]}` or
  `{"b64_json": …}` when `response_format=b64_json` (or `--force-b64`) is used.
- **Structured OpenAI-style errors** — `{"error": {"message", "type", "param", "code"}}`
  with sensible HTTP status mapping (400/401/404/502/504).
- **Flexible configuration** — CLI flags *and* environment variables, loopback
  binding by default.
- **OpenWebUI-native Tool** — Valves, `UserValves` overrides, status/attachment
  events, Native Function Calling compatibility, and optional persistence into
  the OpenWebUI file store so links never expire.
- **No third-party runtime dependencies** — standard library only for the proxy.

## Requirements

- Python **3.10+**.
- A Tencent Cloud TokenHub API key with access to the image models you intend to
  use. International accounts normally use
  `https://tokenhub-intl.tencentcloudmaas.com`; mainland China accounts usually
  use `https://tokenhub.tencentmaas.com`. Both are accepted — the base URL must
  be set to the one that matches your key.
- For the Tool: a running OpenWebUI instance (the Tool imports
  `open_webui.models.files` / `open_webui.storage.provider` when it can, and
  degrades gracefully when those modules are unavailable).
- For the tests: nothing beyond the standard library (`pydantic` is optional;
  the test suite installs a minimal shim when it is missing).

## Repository layout

```
tencentcloud-tokenhub-image-api-proxy-tool/
├── src/
│   ├── openwebui_tokenhub_wand_tool.py       # OpenWebUI Tool (paste into Workspace → Tools)
│   └── tokenhub_wand_openai_proxy.py         # OpenAI-compatible HTTP proxy
├── test/
│   ├── __init__.py                           # enables unittest discovery from repo root
│   ├── test_openwebui_tokenhub_wand_tool.py  # unit/integration tests for the Tool
│   └── test_tokenhub_wand_openai_proxy.py    # unit/end-to-end tests for the proxy
├── LICENSE                                   # MIT License
├── README.md                                 # English documentation (this file)
└── README.zh-CN.md                           # Chinese documentation
```

---

## Part 1 — OpenAI-compatible image proxy

```
 OpenAI SDK / OpenWebUI / any client
              │  /v1/images/generations · /v1/images/edits
              ▼
  src/tokenhub_wand_openai_proxy.py      (stdlib ThreadingHTTPServer)
              │  model name → protocol adapter
              ▼
  Tencent Cloud TokenHub WAND APIs
              │  hy-image · seedream · minimax · wand-vega
              ▼
        image URL / b64_json
```

### Quick start

```bash
export TOKENHUB_API_KEY="sk-your-tokenhub-key"

python3 src/tokenhub_wand_openai_proxy.py
# → TokenHub WAND -> OpenAI proxy listening on http://127.0.0.1:8787
```

Useful flags:

```bash
python3 src/tokenhub_wand_openai_proxy.py \
  --host 127.0.0.1 \
  --port 8787 \
  --upstream https://tokenhub-intl.tencentcloudmaas.com \
  --api-key "$TOKENHUB_API_KEY" \
  --timeout 180 \
  --poll-interval 2.0 \
  --poll-timeout 180 \
  --log-level INFO
```

`python3 src/tokenhub_wand_openai_proxy.py --help` prints the full option list.

### Configuration

Every option has an environment-variable fallback, so the proxy can be run from
a container or systemd unit without command-line flags.

| CLI flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--host` | `WAND_PROXY_HOST` | `127.0.0.1` | Bind address. |
| `--port` | `WAND_PROXY_PORT` | `8787` | Listen port. |
| `--upstream` | `TOKENHUB_BASE_URL` | `https://tokenhub-intl.tencentcloudmaas.com` | TokenHub base URL. A trailing `/v1` is stripped automatically. |
| `--api-key` | `TOKENHUB_API_KEY` | *(empty)* | Fallback key used when a request has no `Authorization` header. |
| `--timeout` | `WAND_PROXY_TIMEOUT` | `180` | Per-request upstream HTTP timeout (seconds). |
| `--poll-interval` | `WAND_PROXY_POLL_INTERVAL` | `2.0` | Polling interval for asynchronous WAND-Vega tasks. |
| `--poll-timeout` | `WAND_PROXY_POLL_TIMEOUT` | `180` | Total polling budget for a WAND-Vega task. |
| `--force-b64` | `WAND_PROXY_FORCE_B64` | off | Always download result URLs and return `b64_json`. Truthy values: `1`, `true`, `yes`, `on`. |
| `--log-level` | `WAND_PROXY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |

API key resolution: the proxy forwards the caller's `Authorization: Bearer …`
token; when the header is absent it falls back to `--api-key` /
`TOKENHUB_API_KEY`; when neither exists the request fails with `401`.

Model IDs may carry an OpenWebUI connection prefix (for example
`my-connection:hy-image-v3.5-preview`); the prefix is stripped before routing.

`size` values of `auto`, empty strings and `null` are treated as "let the model
decide" and are not forwarded upstream.

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/healthz`, `/health` | Liveness probe. Returns `{"status": "ok", "upstream": "…"}`. |
| `GET` | `/v1/models`, `/models` | Lists the supported image models in OpenAI format (`owned_by: tencent-tokenhub`). |
| `POST` | `/v1/images/generations` | Text-to-image. JSON body: `model`, `prompt`, `size`, `n`, `seed`, `response_format`, plus model-specific extras. |
| `POST` | `/v1/images/edits` | Image-to-image / editing. Accepts `multipart/form-data` (`image`, `prompt`, `model`, `size`, `n`, …) **or** JSON with `image` / `images` as URLs, data URIs, or objects. |
| `OPTIONS` | any | CORS preflight (`204`). |

Successful responses follow the OpenAI Images shape:

```json
{
  "created": 1764374400,
  "data": [
    { "url": "https://…/generated.png" },
    { "url": "https://…/generated-2.png" }
  ]
}
```

### Examples

Generate with `curl`:

```bash
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "model": "hy-image-v3.5-preview",
        "prompt": "a red panda surfing a wave, cinematic lighting",
        "size": "2048x2048",
        "n": 1
      }'
```

Edit an image with `multipart/form-data` (the same shape the OpenAI SDK sends):

```bash
curl -s http://127.0.0.1:8787/v1/images/edits \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -F "model=seedream-image-v5.0-flash" \
  -F "prompt=turn this photo into a watercolor painting" \
  -F "image=@cat.png"
```

Request Base64 output:

```bash
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"minimax-image-h3","prompt":"a neon city","response_format":"b64_json"}'
```

With the official OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key="sk-your-tokenhub-key",  # forwarded to TokenHub as the Bearer token
)

result = client.images.generate(
    model="hy-image-v3.5-preview",
    prompt="a lighthouse at dusk, long exposure",
    size="1024x1024",
    n=1,
)
print(result.data[0].url)
```

### Model routing

Routing is prefix-based and case-insensitive; the first matching adapter wins.

| Model prefix | Adapter | Upstream endpoint | Mode |
| --- | --- | --- | --- |
| `hy-image-v3.5*`, `hy-image-3.5*` | Hy-Image-3.5 | `POST /v1/wand/hunyuan-image/v35-generation` | Synchronous, chat-style (`messages` with `image_url` + `text` blocks). `n` up to 4 is fanned out as parallel calls. |
| `hy-image*`, `hunyuan-image*` | Hy-Image-3.0 | `POST /v1/wand/hunyuan-image/v3-generation` | Synchronous, prompt-style. |
| `seedream*` | Seedream | `POST /v1/wand/si-image/generation` | Synchronous; accepts reference `images`. |
| `minimax*` | MiniMax H3 | `POST /v1/wand/minimax-image/generation` or `/edits` | Synchronous; automatically uses `/edits` when reference images are supplied. |
| `wand-vega-image*` | WAND-Vega | `POST /v1/wand/vega-images/tasks`, then `GET …/tasks/{task_id}` | Asynchronous: submit, poll until `completed`/`failed`, then return the result URL(s). |

Anything else is rejected with `400` and `code: "model_not_found"`.

Notes:

- `n` is capped at **4** for Hy-Image-3.5 (each unit is a separate upstream call).
  Other adapters forward `n` as-is; WAND-Vega does not expose `n`.
- `size` is forwarded for Hy-Image, Seedream and MiniMax. WAND-Vega expects
  `aspect_ratio` / `resolution` instead, which are passed through when present.
- WAND-Vega waits up to `--poll-timeout` seconds; exceeding it returns `504`
  with `code: "task_timeout"`.

### Using the proxy from OpenWebUI

1. Start the proxy (bind `127.0.0.1:8787` on the OpenWebUI host, or use a
   reachable address when OpenWebUI runs in Docker — e.g. `host.docker.internal`).
2. In OpenWebUI: **Admin Settings → Connections → OpenAI API**.
   - Base URL: `http://127.0.0.1:8787/v1`
   - API key: any value, or your TokenHub key (it is forwarded upstream).
3. Set **Admin Settings → Images → Image Generation Engine** to `OpenAI`
   (or the engine that uses the OpenAI connection) and pick one of the listed
   image models, e.g. `hy-image-v3.5-preview`.

Because `/v1/models` advertises the image models, they show up in the image
model picker automatically.

### Error format

All failures use the OpenAI error envelope:

```json
{
  "error": {
    "message": "Unsupported model 'foo'. Supported prefixes: …",
    "type": "invalid_request_error",
    "param": null,
    "code": "model_not_found"
  }
}
```

| Status | Typical cause |
| --- | --- |
| `400` | Missing/invalid parameters, unknown model, malformed multipart body. |
| `401` | No `Authorization` header and no fallback API key. |
| `404` | Unknown path. |
| `502` | Upstream HTTP/JSON failure, failed image download, failed task. |
| `504` | Upstream request or WAND-Vega polling timed out. |

---

## Part 2 — OpenWebUI Tool

```
 OpenWebUI chat (Native Function Calling)
              │  generate_image(prompt, …) · edit_image(prompt, …)
              ▼
 src/openwebui_tokenhub_wand_tool.py  (Tools + Valves)
              │  WAND protocol calls (urllib, no extra deps)
              ▼
 Tencent Cloud TokenHub WAND APIs
              │
     ┌────────┴─────────┐
     ▼                  ▼
 Markdown image tag   OpenWebUI file attachment
   (for the model)      (permanent file URL)
```

### Installation

1. Open **Workspace → Tools → +** (new tool) in OpenWebUI.
2. Paste the entire contents of
   [`src/openwebui_tokenhub_wand_tool.py`](src/openwebui_tokenhub_wand_tool.py) and save.
3. Open the tool's **Valves** and set at least:
   - `TENCENT_API_KEY` — your TokenHub key;
   - `TENCENT_BASE_URL` — `https://tokenhub-intl.tencentcloudmaas.com` or
     `https://tokenhub.tencentmaas.com`.
4. Attach the tool to a model (**Workspace → Models → edit → Tools**) or select
   it per chat with the **+** button, and make sure function calling is enabled
   for that model.
5. Ask the model to draw something — it will call `generate_image`
   automatically.

No server process is required for the Tool; it runs inside OpenWebUI.

### Valves

| Valve | Default | Description |
| --- | --- | --- |
| `TENCENT_API_KEY` | *(empty)* | Tencent Cloud TokenHub API key. Required. |
| `TENCENT_BASE_URL` | `https://tokenhub-intl.tencentcloudmaas.com` | TokenHub base URL (international or China mainland site). |
| `DEFAULT_GEN_MODEL` | `hy-image-v3.5-preview` | Default text-to-image model ID. |
| `DEFAULT_EDIT_MODEL` | `hy-image-v3.5-preview` | Default image editing / image-to-image model ID. |
| `DEFAULT_SIZE` | *(empty)* | Default image size, e.g. `1024x1024` or `2048x2048`; empty lets the model decide. |
| `SAVE_TO_OPENWEBUI_FILES` | `true` | Download results into the OpenWebUI file library and return a permanent `/api/v1/files/<id>/content` URL. |
| `RETURN_BASE64` | `true` | When an image cannot be stored as an OpenWebUI file, embed it as a Base64 data URI (avoids the 12-hour link expiry). |
| `DISPLAY_MODE` | `markdown` | `markdown`, `files` or `both` — see [Display modes](#display-modes-and-image-storage). |
| `TIMEOUT` | `180` | Upstream HTTP timeout in seconds. |
| `POLL_INTERVAL` | `2.0` | Polling interval for asynchronous WAND-Vega tasks. |
| `POLL_TIMEOUT` | `180.0` | Overall polling timeout for a WAND-Vega task. |

### User valves

Every user can override the defaults from **Settings → Tools** (when the
administrator allows it):

| User valve | Overrides |
| --- | --- |
| `GEN_MODEL` | `DEFAULT_GEN_MODEL` |
| `EDIT_MODEL` | `DEFAULT_EDIT_MODEL` |
| `SIZE` | `DEFAULT_SIZE` |

Resolution order for both model and size:
explicit function argument → user valve → global valve → built-in default.

### Tool functions

| Function | Parameters | Behaviour |
| --- | --- | --- |
| `generate_image` | `prompt` (required), `model`, `size`, `seed` | Text-to-image. |
| `edit_image` | `prompt` (required), `model`, `size`, `seed`, `image_urls` | Edits an existing image. When `image_urls` is omitted, the Tool scans the conversation backwards for the newest message containing an image (Markdown image, `image_url` part, or uploaded file). Local `/api/v1/files/<id>/content` references are read from disk and converted to data URIs before being sent upstream. |

Both functions return a short natural-language summary plus Markdown image tags;
`DISPLAY_MODE` decides whether images are also pushed as chat attachments.

Errors are returned as readable strings (for example
`Image operation failed: Prompt is required for MiniMax.`) and are also emitted
as `status` events, so the model can explain what went wrong.

### Display modes and image storage

| `DISPLAY_MODE` | What happens |
| --- | --- |
| `markdown` | Returns `![Generated Image](url)` inside the tool output. Works with Native Function Calling because the model can copy the tag into its reply. |
| `files` | Emits a `files` event so OpenWebUI renders the image as an attachment card. |
| `both` | Does both. |

If `SAVE_TO_OPENWEBUI_FILES` is on and a user is present, images are stored via
OpenWebUI's `Storage` + `Files` models and the returned URL is
`/api/v1/files/<id>/content`, which does not expire. Otherwise, when
`RETURN_BASE64` is on, the image is embedded as a data URI; when it is off, the
original (short-lived) TokenHub URL is returned as-is.

> Data URIs are always additionally emitted as a `files` event so the chat can
> render them even when `markdown` mode is selected.

### Example prompts

```
Generate an image of a snow leopard on a mountain ridge at sunrise.
```

```
Create a 2048x2048 poster for a jazz festival, art-deco style.
```

```
Use the image I just uploaded and turn it into a pencil sketch.
```

```
Take the last picture you generated and make it look like watercolor.
```

```
Use seedream-image-v5.0-pro to design a minimalist logo for "Lumen".
```

---

## Supported models

`GET /v1/models` (and the Tool's defaults) expose the following IDs:

| Family | Model IDs |
| --- | --- |
| Hy-Image 3.5 | `hy-image-v3.5-preview` |
| Hy-Image 3.0 | `hy-image-v3` |
| Seedream | `seedream-image-v5.0-flash`, `seedream-image-v5.0-pro`, `seedream-image-v5.0-lite`, `seedream-image-v5.5` |
| MiniMax | `minimax-image-h3`, `minimax-image-h3-highspeed` |
| WAND-Vega | `wand-vega-image-lite`, `wand-vega-image-flash`, `wand-vega-image-pro`, `wand-vega-image-1.5-pro` |

Availability depends on your TokenHub subscription; the proxy does not validate
model IDs beyond their family prefix.

## Protocol mapping

| Capability | OpenAI request | TokenHub WAND call |
| --- | --- | --- |
| List models | `GET /v1/models` | Static list (`build_models_payload`). |
| Text-to-image | `POST /v1/images/generations` | Family-specific endpoint, `prompt` (+ `size`, `seed`, `n`, …). |
| Image edit | `POST /v1/images/edits` | Reference images become `image_url` blocks (Hy-Image-3.5), an `images` array (Seedream / WAND-Vega), or `images: [{image_url}]` (MiniMax `/edits`). |
| Base64 output | `response_format=b64_json` | Result URL downloaded and Base64-encoded locally. |
| Async tasks | *(transparent)* | WAND-Vega submit + poll loop. |

Images can be supplied as public URLs, `data:` URIs, or multipart uploads; the
proxy detects the MIME type from magic bytes, the part header, or the filename.

---

## Tests

Both modules ship with `unittest` suites that spin up local mock TokenHub
servers — no network access and no credentials required.

```bash
cd tencentcloud-tokenhub-image-api-proxy-tool
python3 -m unittest discover -s test -v
```

Expected result:

```
Ran 15 tests in ~1s

OK
```

Coverage highlights:

- **Proxy**: helper normalisation, multipart parsing, `n` fan-out, all five
  adapters, WAND-Vega polling, `b64_json` conversion, error mapping, health and
  model listing.
- **Tool**: Markdown/`files`/`both` display modes, editing from uploaded and
  historical images, WAND-Vega polling, Base64 fallback, error paths, and the
  OpenWebUI file save/read-back round trip (with the OpenWebUI modules stubbed).

## Troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `401 Missing Authorization Bearer API key` | No client key and no `TOKENHUB_API_KEY` / `--api-key` fallback configured. |
| `502 upstream_unreachable` | Wrong `--upstream`, no egress, proxy, or DNS issue. |
| `400 model_not_found` | The model ID does not start with a supported family prefix; check the [routing table](#model-routing). |
| `504 upstream_timeout` / `task_timeout` | Raise `--timeout` / `--poll-timeout`; WAND-Vega tasks can be slow during peak hours. |
| OpenWebUI cannot reach the proxy | Use an address reachable from the OpenWebUI container (`host.docker.internal:8787`) and make sure the proxy binds to an interface the container can see. |
| Tool is never called | Enable function calling for the model and attach the Tool; confirm `TENCENT_API_KEY` is set in Valves. |
| Images disappear after ~12 hours | TokenHub URLs are temporary. Enable `SAVE_TO_OPENWEBUI_FILES` (permanent links) or `RETURN_BASE64` (embedded data). |
| `Failed to download generated image` | The upstream URL expired or is not reachable from the host — try again; if it persists, check network policy. |

## Security notes

- The proxy has **no authentication of its own** and binds to `127.0.0.1` by
  default. Do not expose it to untrusted networks; put an authenticating reverse
  proxy in front if you must.
- It sets `Access-Control-Allow-Origin: *` on responses, so any web page the
  browser can load may call it when it is reachable.
- API keys are forwarded verbatim to TokenHub and are never logged at `INFO`.
- The Tool runs inside OpenWebUI with the server's privileges; it reads local
  files only when resolving `/api/v1/files/<id>/content` references supplied in
  the conversation.
- Prefer environment variables or a secrets manager over command-line keys,
  since process arguments can leak through `ps`.

---

## License

Released under the [MIT License](LICENSE).

Copyright (c) 2026 chnliupu

Commercial use, modification and redistribution are permitted provided that the
copyright notice and this permission notice are retained in all copies or
substantial portions of the software.
