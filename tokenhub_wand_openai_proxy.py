#!/usr/bin/env python3
"""Lightweight OpenAI-compatible image proxy for Tencent Cloud TokenHub WAND protocols.

Translates standard OpenAI Image API requests (/v1/images/generations and
/v1/images/edits, plus /v1/models and /healthz) into Tencent Cloud TokenHub
WAND protocol endpoints for Hy-Image, Seedream, MiniMax, and WAND-Vega-Image.

Zero external dependencies: uses only Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

LOGGER = logging.getLogger("tokenhub_wand_proxy")

DEFAULT_MODELS: tuple[str, ...] = (
    "hy-image-v3.5-preview",
    "hy-image-v3",
    "seedream-image-v5.0-flash",
    "seedream-image-v5.0-pro",
    "seedream-image-v5.0-lite",
    "seedream-image-v5.5",
    "minimax-image-h3",
    "minimax-image-h3-highspeed",
    "wand-vega-image-lite",
    "wand-vega-image-flash",
    "wand-vega-image-pro",
    "wand-vega-image-1.5-pro",
)

SUPPORTED_SIZE_RE = re.compile(r"^\d+x\d+$", re.IGNORECASE)
MAX_HY35_N = 4


class ProxyError(Exception):
    """Structured error mapped to OpenAI JSON error responses."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: str = "invalid_request_error",
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.code = code or error_type


@dataclass(frozen=True)
class ProxyConfig:
    """Runtime configuration for the TokenHub WAND -> OpenAI image proxy."""

    host: str = "127.0.0.1"
    port: int = 8787
    upstream_base: str = "https://tokenhub-intl.tencentcloudmaas.com"
    default_api_key: str = ""
    timeout: float = 180.0
    poll_interval: float = 2.0
    poll_timeout: float = 180.0
    force_b64: bool = False
    log_level: str = "INFO"

    @classmethod
    def from_env_and_args(cls, argv: list[str] | None = None) -> "ProxyConfig":
        """Build configuration from CLI arguments with environment variable defaults."""
        parser = argparse.ArgumentParser(
            description="OpenAI-compatible image proxy for Tencent Cloud TokenHub WAND APIs."
        )
        parser.add_argument(
            "--host",
            default=os.environ.get("WAND_PROXY_HOST", "127.0.0.1"),
            help="Bind address (default: 127.0.0.1 or WAND_PROXY_HOST)",
        )
        parser.add_argument(
            "--port",
            type=int,
            default=int(os.environ.get("WAND_PROXY_PORT", "8787")),
            help="Listen port (default: 8787 or WAND_PROXY_PORT)",
        )
        parser.add_argument(
            "--upstream",
            default=os.environ.get(
                "TOKENHUB_BASE_URL", "https://tokenhub-intl.tencentcloudmaas.com"
            ),
            help="TokenHub base URL (default: https://tokenhub-intl.tencentcloudmaas.com)",
        )
        parser.add_argument(
            "--api-key",
            default=os.environ.get("TOKENHUB_API_KEY", ""),
            help="Fallback TokenHub API key when request lacks Authorization header",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=float(os.environ.get("WAND_PROXY_TIMEOUT", "180")),
            help="Upstream HTTP timeout in seconds (default: 180)",
        )
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=float(os.environ.get("WAND_PROXY_POLL_INTERVAL", "2.0")),
            help="Polling interval in seconds for async WAND-Vega tasks (default: 2.0)",
        )
        parser.add_argument(
            "--poll-timeout",
            type=float,
            default=float(os.environ.get("WAND_PROXY_POLL_TIMEOUT", "180")),
            help="Total polling timeout in seconds for async WAND-Vega tasks (default: 180)",
        )
        parser.add_argument(
            "--force-b64",
            action="store_true",
            default=_parse_bool_env(os.environ.get("WAND_PROXY_FORCE_B64", "")),
            help="Always download image URLs and return b64_json",
        )
        parser.add_argument(
            "--log-level",
            default=os.environ.get("WAND_PROXY_LOG_LEVEL", "INFO"),
            help="Logging level (DEBUG, INFO, WARNING, ERROR)",
        )
        args = parser.parse_args(argv)
        return cls(
            host=args.host,
            port=args.port,
            upstream_base=normalize_upstream_base(args.upstream),
            default_api_key=args.api_key.strip(),
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            poll_timeout=args.poll_timeout,
            force_b64=args.force_b64,
            log_level=args.log_level.upper(),
        )


def _parse_bool_env(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def normalize_upstream_base(url: str) -> str:
    """Normalize TokenHub base URL by stripping trailing slashes and trailing /v1."""
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    if not cleaned:
        raise ProxyError("Upstream base URL must not be empty", status_code=500)
    return cleaned


def normalize_model_name(model: str) -> str:
    """Strip whitespace and optional OpenWebUI connection_id prefix."""
    cleaned = (model or "").strip()
    if ":" in cleaned:
        prefix, rest = cleaned.split(":", 1)
        if rest.strip() and not prefix.lower().startswith(
            ("hy-image", "hunyuan-image", "seedream", "minimax", "wand-vega")
        ):
            cleaned = rest.strip()
    return cleaned


def normalize_size(size: Any) -> str | None:
    """Normalize size parameter, returning None for empty or 'auto' values."""
    if size is None:
        return None
    text = str(size).strip()
    if not text or text.lower() == "auto":
        return None
    return text


def detect_image_mime(
    data: bytes,
    declared_mime: str | None = None,
    filename: str | None = None,
) -> str:
    """Determine image MIME type from magic bytes, declared header, or filename."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"

    if declared_mime:
        mime = declared_mime.split(";", 1)[0].strip().lower()
        if mime.startswith("image/"):
            return mime

    if filename:
        guessed, _ = mimetypes.guess_type(filename)
        if guessed and guessed.startswith("image/"):
            return guessed

    return "image/png"


def bytes_to_data_uri(
    data: bytes,
    declared_mime: str | None = None,
    filename: str | None = None,
) -> str:
    """Encode raw image bytes into a data:<mime>;base64,... URI."""
    mime = detect_image_mime(data, declared_mime=declared_mime, filename=filename)
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def parse_multipart_form_data(
    content_type: str,
    body: bytes,
) -> tuple[dict[str, str], list[str]]:
    """Parse multipart/form-data payload using stdlib email.parser.BytesParser.

    Returns (text_fields, image_data_uris). Repeated 'image' / 'image[]' binary
    or string fields are preserved in order as data URIs or URLs.
    """
    if "multipart/form-data" not in content_type.lower():
        raise ProxyError("Expected multipart/form-data Content-Type", status_code=400)

    header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
        "latin-1"
    )
    message = BytesParser(policy=email_default_policy).parsebytes(header_block + body)
    if not message.is_multipart():
        raise ProxyError("Malformed multipart/form-data request body", status_code=400)

    fields: dict[str, str] = {}
    images: list[str] = []

    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            raw_content = part.get_content()
            payload = (
                raw_content.encode("utf-8")
                if isinstance(raw_content, str)
                else bytes(raw_content)
            )
        filename = part.get_filename()
        part_mime = part.get_content_type()

        if name in {"image", "image[]", "images", "images[]"}:
            if filename or (part_mime and part_mime != "text/plain"):
                if payload:
                    images.append(
                        bytes_to_data_uri(
                            payload, declared_mime=part_mime, filename=filename
                        )
                    )
            else:
                text_val = payload.decode("utf-8", errors="replace").strip()
                if text_val:
                    images.append(text_val)
            continue

        # Preserve non-image fields as UTF-8 strings (ignore mask binary if unneeded).
        if filename is None and name not in fields:
            fields[name] = payload.decode("utf-8", errors="replace").strip()

    return fields, images


def coerce_json_images(payload: dict[str, Any]) -> list[str]:
    """Extract reference/edit image URLs or data URIs from a JSON request body."""
    raw = payload.get("images")
    if raw is None:
        raw = payload.get("image")
    if raw is None:
        return []
    if isinstance(raw, str):
        raw_list = [raw]
    elif isinstance(raw, list):
        raw_list = raw
    else:
        raise ProxyError("'image'/'images' must be a string or list", status_code=400)

    result: list[str] = []
    for item in raw_list:
        if isinstance(item, str) and item.strip():
            result.append(item.strip())
        elif isinstance(item, dict):
            url = item.get("url") or item.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if isinstance(url, str) and url.strip():
                result.append(url.strip())
    return result


def parse_positive_int(value: Any, default: int = 1, name: str = "n") -> int:
    """Parse a positive integer parameter."""
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ProxyError(f"Parameter '{name}' must be an integer", status_code=400) from exc
    if parsed < 1:
        raise ProxyError(f"Parameter '{name}' must be >= 1", status_code=400)
    return parsed


def extract_bearer_token(auth_header: str | None, fallback_key: str) -> str:
    """Extract Bearer token from Authorization header or fall back to configured key."""
    if auth_header:
        stripped = auth_header.strip()
        if stripped.lower().startswith("bearer "):
            token = stripped[7:].strip()
            if token:
                return token
        elif stripped:
            return stripped
    if fallback_key:
        return fallback_key
    raise ProxyError(
        "Missing Authorization Bearer API key",
        status_code=401,
        error_type="authentication_error",
        code="missing_api_key",
    )


def _extract_images_from_standard_data(upstream: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized image items from OpenAI-like `data` arrays."""
    items: list[dict[str, Any]] = []
    data_list = upstream.get("data")
    if not isinstance(data_list, list):
        return items

    for entry in data_list:
        if not isinstance(entry, dict):
            continue
        normalized: dict[str, Any] = {}
        if isinstance(entry.get("url"), str) and entry["url"]:
            normalized["url"] = entry["url"]
        elif isinstance(entry.get("b64_json"), str) and entry["b64_json"]:
            normalized["b64_json"] = entry["b64_json"]
        else:
            continue
        if isinstance(entry.get("revised_prompt"), str) and entry["revised_prompt"]:
            normalized["revised_prompt"] = entry["revised_prompt"]
        items.append(normalized)
    return items


def _extract_images_from_hy35_response(upstream: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract image results from Hy-Image-3.5 completion chunk or fallback formats."""
    items: list[dict[str, Any]] = []
    choices = upstream.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for container_key in ("delta", "message"):
                container = choice.get(container_key)
                if not isinstance(container, dict):
                    continue
                img_wrapper = container.get("image")
                if not isinstance(img_wrapper, dict):
                    continue
                # Primary TokenHub doc 135745 path: choices[*].delta.image.image.url
                inner = img_wrapper.get("image")
                url = None
                b64_json = None
                if isinstance(inner, dict):
                    url = inner.get("url")
                    b64_json = inner.get("b64_json")
                if not url and not b64_json:
                    url = img_wrapper.get("url")
                    b64_json = img_wrapper.get("b64_json")
                if isinstance(url, str) and url:
                    items.append({"url": url})
                elif isinstance(b64_json, str) and b64_json:
                    items.append({"b64_json": b64_json})

    if items:
        return items
    return _extract_images_from_standard_data(upstream)


def _extract_images_from_vega_status(upstream: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract generated image URLs from a completed WAND-Vega task response."""
    items: list[dict[str, Any]] = []
    data = upstream.get("data")
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, dict):
            if isinstance(result.get("image_url"), str) and result["image_url"]:
                items.append({"url": result["image_url"]})
            imgs = result.get("images")
            if isinstance(imgs, list):
                for entry in imgs:
                    if isinstance(entry, str) and entry:
                        items.append({"url": entry})
                    elif isinstance(entry, dict) and isinstance(entry.get("url"), str):
                        items.append({"url": entry["url"]})
        if isinstance(data.get("image_url"), str) and data["image_url"]:
            items.append({"url": data["image_url"]})

    content = upstream.get("content")
    if isinstance(content, dict):
        if isinstance(content.get("image_url"), str) and content["image_url"]:
            items.append({"url": content["image_url"]})
    elif isinstance(content, list):
        for entry in content:
            if isinstance(entry, dict) and isinstance(entry.get("image_url"), str):
                items.append({"url": entry["image_url"]})

    if not items:
        items.extend(_extract_images_from_standard_data(upstream))
    return items


class UpstreamClient:
    """HTTP client wrapper around urllib.request for TokenHub API calls and image downloads."""

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config

    def request_json(
        self,
        method: str,
        path_or_url: str,
        api_key: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an HTTP JSON request to TokenHub and return parsed JSON."""
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            url = f"{self.config.upstream_base}{path_or_url}"

        data_bytes = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        if data_bytes is not None:
            headers["Content-Type"] = "application/json"

        req = Request(url=url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with urlopen(req, timeout=self.config.timeout) as resp:
                raw = resp.read()
        except HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise self._map_http_error(exc.code, err_body) from exc
        except URLError as exc:
            raise ProxyError(
                f"Failed to reach TokenHub upstream: {exc.reason}",
                status_code=502,
                error_type="upstream_connection_error",
                code="upstream_unreachable",
            ) from exc
        except TimeoutError as exc:
            raise ProxyError(
                "TokenHub upstream request timed out",
                status_code=504,
                error_type="timeout_error",
                code="upstream_timeout",
            ) from exc

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProxyError(
                "Invalid JSON received from TokenHub upstream",
                status_code=502,
                error_type="upstream_error",
                code="invalid_upstream_json",
            ) from exc

        if not isinstance(parsed, dict):
            raise ProxyError(
                "Unexpected non-object JSON received from TokenHub upstream",
                status_code=502,
                error_type="upstream_error",
                code="invalid_upstream_payload",
            )
        return parsed

    def download_bytes(self, url: str) -> bytes:
        """Download raw image bytes from an upstream-returned URL."""
        req = Request(url=url, method="GET")
        try:
            with urlopen(req, timeout=self.config.timeout) as resp:
                return resp.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            raise ProxyError(
                f"Failed to download generated image for b64_json conversion: {exc}",
                status_code=502,
                error_type="upstream_error",
                code="image_download_failed",
            ) from exc

    @staticmethod
    def _map_http_error(status_code: int, raw_body: str) -> ProxyError:
        message = raw_body.strip() or f"TokenHub upstream returned HTTP {status_code}"
        error_type = "upstream_error"
        code = f"upstream_{status_code}"
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("error"), dict):
                    err = parsed["error"]
                    message = str(err.get("message") or message)
                    error_type = str(err.get("type") or error_type)
                    code = str(err.get("code") or code)
                elif parsed.get("message"):
                    message = str(parsed["message"])
        except json.JSONDecodeError:
            pass
        mapped_status = status_code if 400 <= status_code < 500 else 502
        return ProxyError(
            message=message,
            status_code=mapped_status,
            error_type=error_type,
            code=code,
        )


def _copy_optional(
    src: dict[str, Any], dst: dict[str, Any], keys: tuple[str, ...]
) -> None:
    for key in keys:
        val = src.get(key)
        if val is not None and val != "":
            dst[key] = val


class BaseWandAdapter:
    """Protocol adapter interface for a TokenHub WAND image model family."""

    name: str = "base"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError


class Hy35Adapter(BaseWandAdapter):
    """Adapter for Hy-Image-3.5 (OpenAI-chat-like WAND protocol)."""

    name = "hy35"
    endpoint = "/v1/wand/hunyuan-image/v35-generation"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        content_blocks: list[dict[str, Any]] = []
        for img in images:
            content_blocks.append({"type": "image_url", "image_url": {"url": img}})
        if prompt:
            content_blocks.append({"type": "text", "text": prompt})
        if not content_blocks:
            raise ProxyError("Parameter 'prompt' is required", status_code=400)

        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content_blocks}],
        }
        size = normalize_size(params.get("size"))
        if size is not None:
            body["size"] = size
        _copy_optional(params, body, ("seed", "watermark", "generate_max_pixels"))

        n = min(parse_positive_int(params.get("n"), default=1), MAX_HY35_N)
        if n == 1:
            resp = client.request_json("POST", self.endpoint, api_key, payload=body)
            items = _extract_images_from_hy35_response(resp)
            if not items:
                raise ProxyError(
                    "Hy-Image-3.5 response contained no image URL",
                    status_code=502,
                    error_type="upstream_error",
                )
            return items

        def _single_call() -> list[dict[str, Any]]:
            resp = client.request_json("POST", self.endpoint, api_key, payload=body)
            return _extract_images_from_hy35_response(resp)

        aggregated: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=n) as pool:
            futures = [pool.submit(_single_call) for _ in range(n)]
            for fut in futures:
                aggregated.extend(fut.result())
        if not aggregated:
            raise ProxyError(
                "Hy-Image-3.5 responses contained no image URLs",
                status_code=502,
                error_type="upstream_error",
            )
        return aggregated


class Hy30Adapter(BaseWandAdapter):
    """Adapter for Hy-Image-3.0."""

    name = "hy30"
    endpoint = "/v1/wand/hunyuan-image/v3-generation"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        if not prompt:
            raise ProxyError("Parameter 'prompt' is required", status_code=400)
        body: dict[str, Any] = {"model": model, "prompt": prompt}
        size = normalize_size(params.get("size"))
        if size is not None:
            body["size"] = size
        if params.get("n") is not None:
            body["n"] = parse_positive_int(params.get("n"), default=1)
        _copy_optional(params, body, ("seed", "revise", "watermark"))

        resp = client.request_json("POST", self.endpoint, api_key, payload=body)
        items = _extract_images_from_standard_data(resp)
        if not items:
            raise ProxyError(
                "Hy-Image-3.0 response contained no images",
                status_code=502,
                error_type="upstream_error",
            )
        return items


class SeedreamAdapter(BaseWandAdapter):
    """Adapter for Seedream image generation & reference-guided editing."""

    name = "seedream"
    endpoint = "/v1/wand/si-image/generation"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        if not prompt and not images:
            raise ProxyError("Parameter 'prompt' is required", status_code=400)
        body: dict[str, Any] = {"model": model}
        if prompt:
            body["prompt"] = prompt
        if images:
            body["images"] = images
        size = normalize_size(params.get("size"))
        if size is not None:
            body["size"] = size
        if params.get("n") is not None:
            body["n"] = parse_positive_int(params.get("n"), default=1)
        _copy_optional(params, body, ("response_format", "seed", "watermark"))

        resp = client.request_json("POST", self.endpoint, api_key, payload=body)
        items = _extract_images_from_standard_data(resp)
        if not items:
            raise ProxyError(
                "Seedream response contained no images",
                status_code=502,
                error_type="upstream_error",
            )
        return items


class MinimaxAdapter(BaseWandAdapter):
    """Adapter for MiniMax H3-Image generation and editing endpoints."""

    name = "minimax"
    gen_endpoint = "/v1/wand/minimax-image/generation"
    edit_endpoint = "/v1/wand/minimax-image/edits"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        if not prompt:
            raise ProxyError("Parameter 'prompt' is required", status_code=400)

        body: dict[str, Any] = {"model": model, "prompt": prompt}
        size = normalize_size(params.get("size"))
        if size is not None:
            body["size"] = size
        if params.get("n") is not None:
            body["n"] = parse_positive_int(params.get("n"), default=1)
        _copy_optional(params, body, ("response_format", "aspect_ratio", "seed"))

        use_edit = is_edit or bool(images)
        endpoint = self.edit_endpoint if use_edit else self.gen_endpoint
        if use_edit and images:
            body["images"] = [{"image_url": img} for img in images]

        resp = client.request_json("POST", endpoint, api_key, payload=body)
        items = _extract_images_from_standard_data(resp)
        if not items:
            raise ProxyError(
                "MiniMax response contained no images",
                status_code=502,
                error_type="upstream_error",
            )
        return items


class WandVegaAdapter(BaseWandAdapter):
    """Adapter for asynchronous WAND-Vega-Image task submission and polling."""

    name = "wand_vega"
    tasks_endpoint = "/v1/wand/vega-images/tasks"

    def execute(
        self,
        client: UpstreamClient,
        api_key: str,
        model: str,
        prompt: str,
        images: list[str],
        params: dict[str, Any],
        is_edit: bool,
    ) -> list[dict[str, Any]]:
        if not prompt:
            raise ProxyError("Parameter 'prompt' is required", status_code=400)

        body: dict[str, Any] = {"model": model, "prompt": prompt}
        if images:
            body["images"] = images
        _copy_optional(params, body, ("aspect_ratio", "resolution", "seed"))

        submit_resp = client.request_json(
            "POST", self.tasks_endpoint, api_key, payload=body
        )
        task_id = None
        if isinstance(submit_resp.get("data"), dict):
            task_id = submit_resp["data"].get("task_id") or submit_resp["data"].get("id")
        if not task_id:
            task_id = submit_resp.get("task_id") or submit_resp.get("id")
        if not task_id:
            raise ProxyError(
                "WAND-Vega task submission response missing task_id",
                status_code=502,
                error_type="upstream_error",
            )

        poll_path = f"{self.tasks_endpoint}/{task_id}"
        deadline = time.monotonic() + client.config.poll_timeout
        while True:
            status_resp = client.request_json("GET", poll_path, api_key)
            data_obj = (
                status_resp.get("data")
                if isinstance(status_resp.get("data"), dict)
                else status_resp
            )
            status = str(data_obj.get("status") or "").strip().lower()
            if status in {"completed", "succeeded", "success", "done"}:
                items = _extract_images_from_vega_status(status_resp)
                if not items:
                    raise ProxyError(
                        "WAND-Vega task completed without image URL",
                        status_code=502,
                        error_type="upstream_error",
                    )
                return items
            if status in {"failed", "error", "cancelled", "canceled"}:
                err_msg = (
                    data_obj.get("error")
                    or data_obj.get("message")
                    or status_resp.get("message")
                    or f"WAND-Vega task {task_id} failed"
                )
                raise ProxyError(
                    str(err_msg),
                    status_code=502,
                    error_type="upstream_error",
                    code="task_failed",
                )
            if time.monotonic() >= deadline:
                raise ProxyError(
                    f"Timed out waiting for WAND-Vega task {task_id}",
                    status_code=504,
                    error_type="timeout_error",
                    code="task_timeout",
                )
            time.sleep(client.config.poll_interval)


ADAPTER_REGISTRY: tuple[tuple[tuple[str, ...], BaseWandAdapter], ...] = (
    (("hy-image-v3.5", "hy-image-3.5"), Hy35Adapter()),
    (("hy-image", "hunyuan-image"), Hy30Adapter()),
    (("seedream",), SeedreamAdapter()),
    (("minimax",), MinimaxAdapter()),
    (("wand-vega-image",), WandVegaAdapter()),
)


def resolve_adapter(model: str) -> tuple[str, BaseWandAdapter]:
    """Resolve normalized model name and its WAND protocol adapter."""
    cleaned = normalize_model_name(model)
    lower = cleaned.lower()
    for prefixes, adapter in ADAPTER_REGISTRY:
        if any(lower.startswith(prefix) for prefix in prefixes):
            return cleaned, adapter
    raise ProxyError(
        f"Unsupported model '{model}'. Supported prefixes: "
        "hy-image-v3.5*, hy-image-v3*, seedream*, minimax*, wand-vega-image*",
        status_code=400,
        error_type="invalid_request_error",
        code="model_not_found",
    )


def process_image_request(
    config: ProxyConfig,
    client: UpstreamClient,
    api_key: str,
    model: str,
    prompt: str,
    images: list[str],
    params: dict[str, Any],
    is_edit: bool,
) -> dict[str, Any]:
    """Dispatch an image generation/edit request and format OpenAI response."""
    resolved_model, adapter = resolve_adapter(model)
    LOGGER.info(
        "Forwarding %s request model=%s adapter=%s images=%d",
        "edit" if is_edit else "generation",
        resolved_model,
        adapter.name,
        len(images),
    )

    items = adapter.execute(
        client=client,
        api_key=api_key,
        model=resolved_model,
        prompt=prompt,
        images=images,
        params=params,
        is_edit=is_edit,
    )

    want_b64 = (
        config.force_b64
        or str(params.get("response_format") or "").strip().lower() == "b64_json"
    )
    if want_b64:
        converted: list[dict[str, Any]] = []
        for item in items:
            new_item = dict(item)
            if "b64_json" not in new_item and "url" in new_item:
                raw_bytes = client.download_bytes(new_item.pop("url"))
                new_item["b64_json"] = base64.b64encode(raw_bytes).decode("ascii")
            converted.append(new_item)
        items = converted

    return {
        "created": int(time.time()),
        "data": items,
    }


def build_models_payload() -> dict[str, Any]:
    """Return an OpenAI-compatible /v1/models listing of supported WAND image models."""
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": now,
                "owned_by": "tencent-tokenhub",
            }
            for model_id in DEFAULT_MODELS
        ],
    }


class WandOpenAIProxyHandler(BaseHTTPRequestHandler):
    """HTTP request handler exposing OpenAI-compatible image endpoints."""

    server_version = "TokenHubWandProxy/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def proxy_config(self) -> ProxyConfig:
        return self.server.proxy_config  # type: ignore[attr-defined]

    @property
    def upstream_client(self) -> UpstreamClient:
        return self.server.upstream_client  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error(self, err: ProxyError) -> None:
        self._send_json(
            err.status_code,
            {
                "error": {
                    "message": err.message,
                    "type": err.error_type,
                    "param": None,
                    "code": err.code,
                }
            },
        )

    def _read_body(self) -> bytes:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return b""
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ProxyError("Invalid Content-Length header", status_code=400) from exc
        if length < 0:
            raise ProxyError("Invalid negative Content-Length", status_code=400)
        return self.rfile.read(length)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in {"/healthz", "/health"}:
            self._send_json(
                200,
                {
                    "status": "ok",
                    "upstream": self.proxy_config.upstream_base,
                },
            )
            return
        if path in {"/v1/models", "/models"}:
            self._send_json(200, build_models_payload())
            return
        self._send_error(
            ProxyError(
                f"Unknown GET path: {path}",
                status_code=404,
                error_type="not_found_error",
                code="not_found",
            )
        )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in {"/v1/images/generations", "/images/generations"}:
                self._handle_generations()
                return
            if path in {"/v1/images/edits", "/images/edits"}:
                self._handle_edits()
                return
            raise ProxyError(
                f"Unknown POST path: {path}",
                status_code=404,
                error_type="not_found_error",
                code="not_found",
            )
        except ProxyError as err:
            LOGGER.warning("Request failed (%s): %s", err.status_code, err.message)
            self._send_error(err)
        except Exception as exc:  # pragma: no cover - defensive boundary
            LOGGER.exception("Unhandled proxy error")
            self._send_error(
                ProxyError(
                    f"Internal proxy error: {exc}",
                    status_code=500,
                    error_type="internal_error",
                    code="internal_error",
                )
            )

    def _parse_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            raise ProxyError("Empty JSON request body", status_code=400)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProxyError("Invalid JSON request body", status_code=400) from exc
        if not isinstance(parsed, dict):
            raise ProxyError("JSON request body must be an object", status_code=400)
        return parsed

    def _handle_generations(self) -> None:
        api_key = extract_bearer_token(
            self.headers.get("Authorization"), self.proxy_config.default_api_key
        )
        payload = self._parse_json_body()
        model = str(payload.get("model") or DEFAULT_MODELS[0])
        prompt = str(payload.get("prompt") or "").strip()
        images = coerce_json_images(payload)
        result = process_image_request(
            config=self.proxy_config,
            client=self.upstream_client,
            api_key=api_key,
            model=model,
            prompt=prompt,
            images=images,
            params=payload,
            is_edit=False,
        )
        self._send_json(200, result)

    def _handle_edits(self) -> None:
        api_key = extract_bearer_token(
            self.headers.get("Authorization"), self.proxy_config.default_api_key
        )
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" in content_type.lower():
            raw = self._read_body()
            fields, images = parse_multipart_form_data(content_type, raw)
            params: dict[str, Any] = dict(fields)
            model = str(fields.get("model") or DEFAULT_MODELS[0])
            prompt = str(fields.get("prompt") or "").strip()
        else:
            payload = self._parse_json_body()
            params = payload
            model = str(payload.get("model") or DEFAULT_MODELS[0])
            prompt = str(payload.get("prompt") or "").strip()
            images = coerce_json_images(payload)

        if not images:
            raise ProxyError(
                "At least one input 'image' is required for /v1/images/edits",
                status_code=400,
            )

        result = process_image_request(
            config=self.proxy_config,
            client=self.upstream_client,
            api_key=api_key,
            model=model,
            prompt=prompt,
            images=images,
            params=params,
            is_edit=True,
        )
        self._send_json(200, result)


class WandProxyHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying proxy configuration and upstream client."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, config: ProxyConfig) -> None:
        self.proxy_config = config
        self.upstream_client = UpstreamClient(config)
        super().__init__((config.host, config.port), WandOpenAIProxyHandler)


def create_server(config: ProxyConfig) -> WandProxyHTTPServer:
    """Instantiate a configured WandProxyHTTPServer."""
    return WandProxyHTTPServer(config)


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    config = ProxyConfig.from_env_and_args(argv)
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    server = create_server(config)
    LOGGER.info(
        "TokenHub WAND -> OpenAI proxy listening on http://%s:%d (upstream=%s)",
        config.host,
        config.port,
        config.upstream_base,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down proxy...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
