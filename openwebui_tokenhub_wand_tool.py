"""
title: Tencent TokenHub WAND Image Tool
author: openwebui-user
version: 0.1.0
description: Allow any OpenWebUI chat model to generate and edit images via Tencent Cloud TokenHub WAND protocols (Hy-Image, Seedream, MiniMax, WAND-Vega).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid

from pydantic import BaseModel, Field

MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
OPENWEBUI_FILE_URL_RE = re.compile(
    r"(?:^|/)api/v1/files/([0-9a-fA-F-]+)(?:/content)?(?:\?.*)?$"
)
MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


class WandToolError(Exception):
    """Readable error raised on invalid parameters, missing key, or upstream failure."""


def _normalize_base_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


def _normalize_size(size: Any) -> Optional[str]:
    if size is None:
        return None
    text = str(size).strip()
    if not text or text.lower() == "auto":
        return None
    return text


def _detect_image_mime(data: bytes, header_mime: str = "") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    mime = (header_mime or "").split(";", 1)[0].strip().lower()
    if mime.startswith("image/"):
        return mime
    return "image/png"


def _extract_images_from_message(msg: dict[str, Any]) -> list[str]:
    """Extract image URLs or data URIs from a single OpenWebUI chat message."""
    images: list[str] = []
    content = msg.get("content")

    def _add(url: Any) -> None:
        if isinstance(url, str):
            val = url.strip()
            if val and val not in images:
                images.append(val)

    def _scan_text(text: str) -> None:
        for match in MARKDOWN_IMAGE_RE.finditer(text):
            _add(match.group(1))

    if isinstance(content, str):
        _scan_text(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = str(part.get("type") or "").lower()
            if part_type == "text" and isinstance(part.get("text"), str):
                _scan_text(part["text"])
            elif part_type in {"image_url", "input_image", "image"}:
                img_obj = part.get("image_url")
                if isinstance(img_obj, dict):
                    _add(img_obj.get("url"))
                elif isinstance(img_obj, str):
                    _add(img_obj)
                else:
                    _add(part.get("url"))

    files = msg.get("files")
    if isinstance(files, list):
        for entry in files:
            if isinstance(entry, dict):
                ftype = str(entry.get("type") or "").lower()
                if ftype in {"", "image"} or ftype.startswith("image/"):
                    _add(entry.get("url"))

    return images


def _extract_latest_images(messages: Optional[list[dict[str, Any]]]) -> list[str]:
    """Find images from the most recent message in conversation history containing images."""
    if not isinstance(messages, list):
        return []
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        found = _extract_images_from_message(msg)
        if found:
            return found
    return []


def _extract_images_from_standard_data(upstream: dict[str, Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    data_list = upstream.get("data")
    if not isinstance(data_list, list):
        return items
    for entry in data_list:
        if not isinstance(entry, dict):
            continue
        item: dict[str, str] = {}
        if isinstance(entry.get("url"), str) and entry["url"]:
            item["url"] = entry["url"]
        elif isinstance(entry.get("b64_json"), str) and entry["b64_json"]:
            item["b64_json"] = entry["b64_json"]
        else:
            continue
        if isinstance(entry.get("revised_prompt"), str) and entry["revised_prompt"]:
            item["revised_prompt"] = entry["revised_prompt"]
        items.append(item)
    return items


def _extract_images_from_hy35(upstream: dict[str, Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    choices = upstream.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for key in ("delta", "message"):
                container = choice.get(key)
                if not isinstance(container, dict):
                    continue
                img_wrapper = container.get("image")
                if not isinstance(img_wrapper, dict):
                    continue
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


def _extract_images_from_vega_status(upstream: dict[str, Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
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


class Tools:
    """OpenWebUI Tool exposing Tencent Cloud TokenHub WAND image generation & editing."""

    class Valves(BaseModel):
        TENCENT_API_KEY: str = Field(
            default="",
            description="Tencent Cloud TokenHub API key.",
        )
        TENCENT_BASE_URL: str = Field(
            default="https://tokenhub-intl.tencentcloudmaas.com",
            description="Tencent Cloud TokenHub base URL (international or China mainland site).",
        )
        DEFAULT_GEN_MODEL: str = Field(
            default="hy-image-v3.5-preview",
            description="Default text-to-image model ID.",
        )
        DEFAULT_EDIT_MODEL: str = Field(
            default="hy-image-v3.5-preview",
            description="Default image editing (image-to-image) model ID.",
        )
        DEFAULT_SIZE: str = Field(
            default="",
            description="Default image size, e.g. 1024x1024 or 2048x2048; leave empty to let the model decide.",
        )
        SAVE_TO_OPENWEBUI_FILES: bool = Field(
            default=True,
            description=(
                "Automatically download and store images in the OpenWebUI file "
                "library (returns a permanent /api/v1/files/<id>/content URL that "
                "works with Native Function Calling and never expires)."
            ),
        )
        RETURN_BASE64: bool = Field(
            default=True,
            description=(
                "When an image cannot be stored as an OpenWebUI file, download the "
                "temporary image URL and convert it to a Base64 data URI (avoids the "
                "12-hour link expiry)."
            ),
        )
        DISPLAY_MODE: str = Field(
            default="markdown",
            description=(
                "How images are returned: markdown (Markdown image tags in the model "
                "output, compatible with Native Function Calling), files (pushed as "
                "image attachment cards), or both."
            ),
        )
        TIMEOUT: int = Field(
            default=180,
            description="Upstream HTTP request timeout in seconds.",
        )
        POLL_INTERVAL: float = Field(
            default=2.0,
            description="Polling interval in seconds for asynchronous WAND-Vega tasks.",
        )
        POLL_TIMEOUT: float = Field(
            default=180.0,
            description="Overall polling timeout in seconds for asynchronous WAND-Vega tasks.",
        )

    class UserValves(BaseModel):
        GEN_MODEL: str = Field(
            default="",
            description="Per-user override for the default text-to-image model ID.",
        )
        EDIT_MODEL: str = Field(
            default="",
            description="Per-user override for the default image editing model ID.",
        )
        SIZE: str = Field(
            default="",
            description="Per-user override for the default image size.",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()
        self.citation = False

    def _get_user_valve(self, __user__: Optional[dict[str, Any]], key: str) -> str:
        if not isinstance(__user__, dict):
            return ""
        uv = __user__.get("valves")
        if isinstance(uv, dict):
            return str(uv.get(key) or "").strip()
        if uv is not None:
            return str(getattr(uv, key, "") or "").strip()
        return ""

    def _http_json(
        self,
        method: str,
        path: str,
        api_key: str,
        base_url: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{base_url}{path}"
        data = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        req = Request(url=url, data=data, headers=headers, method=method.upper())
        try:
            with urlopen(req, timeout=self.valves.TIMEOUT) as resp:
                raw = resp.read()
        except HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")
            msg = err_text.strip() or f"HTTP {exc.code}"
            try:
                parsed_err = json.loads(err_text)
                if isinstance(parsed_err, dict):
                    if isinstance(parsed_err.get("error"), dict):
                        msg = str(parsed_err["error"].get("message") or msg)
                    elif parsed_err.get("message"):
                        msg = str(parsed_err["message"])
            except json.JSONDecodeError:
                pass
            raise WandToolError(f"TokenHub API error ({exc.code}): {msg}") from exc
        except URLError as exc:
            raise WandToolError(
                f"Failed to reach TokenHub upstream ({url}): {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise WandToolError(
                f"TokenHub request timed out after {self.valves.TIMEOUT}s"
            ) from exc

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WandToolError("Invalid JSON response from TokenHub") from exc
        if not isinstance(parsed, dict):
            raise WandToolError("Unexpected non-object JSON response from TokenHub")
        return parsed

    def _download_image_bytes(self, url: str) -> tuple[bytes, str]:
        req = Request(url=url, method="GET")
        try:
            with urlopen(req, timeout=self.valves.TIMEOUT) as resp:
                header_mime = resp.headers.get("Content-Type", "")
                raw = resp.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            raise WandToolError(f"Failed to download generated image: {exc}") from exc
        mime = _detect_image_mime(raw, header_mime=header_mime)
        return raw, mime

    def _download_as_data_uri(self, url: str) -> str:
        raw, mime = self._download_image_bytes(url)
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"

    def _save_bytes_to_openwebui_files(
        self, raw_bytes: bytes, mime: str, user_id: str
    ) -> Optional[str]:
        """Persist generated image bytes into OpenWebUI's Files + Storage backend."""
        if not user_id:
            return None
        try:
            from open_webui.models.files import FileForm, Files
            from open_webui.storage.provider import Storage
        except ImportError:
            return None

        try:
            ext = MIME_TO_EXT.get(mime, "png")
            file_id = str(uuid.uuid4())
            filename = f"wand-{file_id[:8]}.{ext}"
            storage_filename = f"{file_id}_{filename}"
            upload_result = Storage.upload_file(
                io.BytesIO(raw_bytes), storage_filename
            )
            file_path = (
                upload_result[1]
                if isinstance(upload_result, tuple) and len(upload_result) >= 2
                else str(upload_result)
            )
            Files.insert_new_file(
                user_id,
                FileForm(
                    id=file_id,
                    filename=filename,
                    path=file_path,
                    meta={
                        "name": filename,
                        "content_type": mime,
                        "size": len(raw_bytes),
                        "source": "tokenhub_wand_tool",
                    },
                ),
            )
            return f"/api/v1/files/{file_id}/content"
        except Exception:
            return None

    def _resolve_local_file_to_data_uri(self, image_ref: str) -> str:
        """Convert an OpenWebUI `/api/v1/files/<id>/content` URL into a data URI for editing."""
        match = OPENWEBUI_FILE_URL_RE.search((image_ref or "").strip())
        if not match:
            return image_ref
        file_id = match.group(1)
        try:
            from open_webui.models.files import Files
            from open_webui.storage.provider import Storage

            record = Files.get_file_by_id(file_id)
            if not record or not getattr(record, "path", None):
                return image_ref
            resolved_path = Storage.get_file(record.path)
            if not resolved_path or not os.path.exists(resolved_path):
                resolved_path = record.path
            with open(resolved_path, "rb") as f:
                raw_bytes = f.read()
            mime = _detect_image_mime(raw_bytes)
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return f"data:{mime};base64,{b64}"
        except Exception:
            return image_ref

    def _invoke_wand_sync(
        self,
        model: str,
        api_key: str,
        base_url: str,
        prompt: str,
        images: list[str],
        size: Optional[str],
        seed: Optional[int],
    ) -> list[dict[str, str]]:
        lower = model.lower()

        if lower.startswith(("hy-image-v3.5", "hy-image-3.5")):
            blocks: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": img}} for img in images
            ]
            if prompt:
                blocks.append({"type": "text", "text": prompt})
            if not blocks:
                raise WandToolError("Prompt or source image is required.")
            payload: dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": blocks}],
            }
            if size:
                payload["size"] = size
            if seed is not None:
                payload["seed"] = seed
            resp = self._http_json(
                "POST",
                "/v1/wand/hunyuan-image/v35-generation",
                api_key,
                base_url,
                payload,
            )
            items = _extract_images_from_hy35(resp)
            if not items:
                raise WandToolError("Hy-Image-3.5 returned no image.")
            return items

        if lower.startswith(("hy-image", "hunyuan-image")):
            if not prompt:
                raise WandToolError("Prompt is required for Hy-Image-3.0.")
            payload = {"model": model, "prompt": prompt}
            if size:
                payload["size"] = size
            if seed is not None:
                payload["seed"] = seed
            resp = self._http_json(
                "POST",
                "/v1/wand/hunyuan-image/v3-generation",
                api_key,
                base_url,
                payload,
            )
            items = _extract_images_from_standard_data(resp)
            if not items:
                raise WandToolError("Hy-Image-3.0 returned no image.")
            return items

        if lower.startswith("seedream"):
            if not prompt and not images:
                raise WandToolError("Prompt or source image is required for Seedream.")
            payload = {"model": model}
            if prompt:
                payload["prompt"] = prompt
            if images:
                payload["images"] = images
            if size:
                payload["size"] = size
            if seed is not None:
                payload["seed"] = seed
            resp = self._http_json(
                "POST",
                "/v1/wand/si-image/generation",
                api_key,
                base_url,
                payload,
            )
            items = _extract_images_from_standard_data(resp)
            if not items:
                raise WandToolError("Seedream returned no image.")
            return items

        if lower.startswith("minimax"):
            if not prompt:
                raise WandToolError("Prompt is required for MiniMax.")
            payload = {"model": model, "prompt": prompt}
            if size:
                payload["size"] = size
            if seed is not None:
                payload["seed"] = seed
            if images:
                endpoint = "/v1/wand/minimax-image/edits"
                payload["images"] = [{"image_url": img} for img in images]
            else:
                endpoint = "/v1/wand/minimax-image/generation"
            resp = self._http_json("POST", endpoint, api_key, base_url, payload)
            items = _extract_images_from_standard_data(resp)
            if not items:
                raise WandToolError("MiniMax returned no image.")
            return items

        if lower.startswith("wand-vega-image"):
            if not prompt:
                raise WandToolError("Prompt is required for WAND-Vega.")
            payload = {"model": model, "prompt": prompt}
            if images:
                payload["images"] = images
            if seed is not None:
                payload["seed"] = seed
            submit_resp = self._http_json(
                "POST",
                "/v1/wand/vega-images/tasks",
                api_key,
                base_url,
                payload,
            )
            task_id = None
            if isinstance(submit_resp.get("data"), dict):
                task_id = submit_resp["data"].get("task_id") or submit_resp["data"].get(
                    "id"
                )
            if not task_id:
                task_id = submit_resp.get("task_id") or submit_resp.get("id")
            if not task_id:
                raise WandToolError("WAND-Vega task submission returned no task_id.")

            poll_path = f"/v1/wand/vega-images/tasks/{task_id}"
            deadline = time.monotonic() + self.valves.POLL_TIMEOUT
            while True:
                status_resp = self._http_json("GET", poll_path, api_key, base_url)
                data_obj = (
                    status_resp.get("data")
                    if isinstance(status_resp.get("data"), dict)
                    else status_resp
                )
                status = str(data_obj.get("status") or "").strip().lower()
                if status in {"completed", "succeeded", "success", "done"}:
                    items = _extract_images_from_vega_status(status_resp)
                    if not items:
                        raise WandToolError(
                            "WAND-Vega task completed without an image URL."
                        )
                    return items
                if status in {"failed", "error", "cancelled", "canceled"}:
                    err_msg = (
                        data_obj.get("error")
                        or data_obj.get("message")
                        or status_resp.get("message")
                        or f"task {task_id} failed"
                    )
                    raise WandToolError(f"WAND-Vega task failed: {err_msg}")
                if time.monotonic() >= deadline:
                    raise WandToolError(f"Timed out waiting for WAND-Vega task {task_id}.")
                time.sleep(self.valves.POLL_INTERVAL)

        raise WandToolError(
            f"Unsupported model '{model}'. Supported prefixes: "
            "hy-image-v3.5*, hy-image-v3*, seedream*, minimax*, wand-vega-image*"
        )

    def _materialize_items(
        self, items: list[dict[str, str]], user_id: str = ""
    ) -> list[dict[str, str]]:
        resolved: list[dict[str, str]] = []
        save_local = bool(self.valves.SAVE_TO_OPENWEBUI_FILES and user_id)
        for item in items:
            ref = ""
            if item.get("b64_json"):
                if save_local:
                    try:
                        raw_bytes = base64.b64decode(item["b64_json"])
                        mime = _detect_image_mime(raw_bytes)
                        saved_url = self._save_bytes_to_openwebui_files(
                            raw_bytes, mime, user_id
                        )
                        if saved_url:
                            ref = saved_url
                    except Exception:
                        ref = ""
                if not ref:
                    ref = f"data:image/png;base64,{item['b64_json']}"
            elif item.get("url"):
                if save_local or self.valves.RETURN_BASE64:
                    raw_bytes, mime = self._download_image_bytes(item["url"])
                    if save_local:
                        saved_url = self._save_bytes_to_openwebui_files(
                            raw_bytes, mime, user_id
                        )
                        if saved_url:
                            ref = saved_url
                    if not ref:
                        if self.valves.RETURN_BASE64:
                            b64 = base64.b64encode(raw_bytes).decode("ascii")
                            ref = f"data:{mime};base64,{b64}"
                        else:
                            ref = item["url"]
                else:
                    ref = item["url"]
            if not ref:
                continue
            entry: dict[str, str] = {"ref": ref}
            if item.get("revised_prompt"):
                entry["revised_prompt"] = item["revised_prompt"]
            resolved.append(entry)
        return resolved

    @staticmethod
    async def _emit(
        emitter: Optional[Callable[[dict[str, Any]], Awaitable[None]]],
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        if emitter is not None:
            await emitter({"type": event_type, "data": data})

    async def _run_and_emit(
        self,
        model: str,
        prompt: str,
        images: list[str],
        size: Optional[str],
        seed: Optional[int],
        __event_emitter__: Optional[Callable[[dict[str, Any]], Awaitable[None]]],
        user_id: str = "",
    ) -> str:
        api_key = (self.valves.TENCENT_API_KEY or "").strip()
        if not api_key:
            return (
                "Error: TENCENT_API_KEY is not configured. "
                "Please set it in the Tool's Valves settings."
            )

        base_url = _normalize_base_url(self.valves.TENCENT_BASE_URL)
        if not base_url:
            return "Error: TENCENT_BASE_URL is not configured."

        action_label = "edit an image" if images else "generate an image"
        await self._emit(
            __event_emitter__,
            "status",
            {"description": f"Calling {model} to {action_label}...", "done": False},
        )

        try:
            raw_items = await asyncio.to_thread(
                self._invoke_wand_sync,
                model,
                api_key,
                base_url,
                prompt,
                images,
                size,
                seed,
            )
            resolved = await asyncio.to_thread(
                self._materialize_items, raw_items, user_id
            )
        except WandToolError as exc:
            await self._emit(
                __event_emitter__,
                "status",
                {"description": str(exc), "done": True},
            )
            return f"Image operation failed: {exc}"
        except Exception as exc:  # pragma: no cover - defensive boundary
            await self._emit(
                __event_emitter__,
                "status",
                {"description": f"Unexpected error: {exc}", "done": True},
            )
            return f"Image operation failed: {exc}"

        if not resolved:
            await self._emit(
                __event_emitter__,
                "status",
                {"description": "No image results were returned.", "done": True},
            )
            return "Image operation failed: no images returned."

        display_mode = (self.valves.DISPLAY_MODE or "markdown").strip().lower()
        http_entries = [
            entry for entry in resolved if not entry["ref"].startswith("data:")
        ]
        has_data_uri = len(http_entries) < len(resolved)

        if __event_emitter__ is not None and (
            display_mode in {"files", "both"} or has_data_uri
        ):
            file_entries = [
                {
                    "type": "image",
                    "url": entry["ref"],
                    "name": f"wand-image-{idx}.png",
                }
                for idx, entry in enumerate(resolved, start=1)
            ]
            await self._emit(__event_emitter__, "files", {"files": file_entries})

        await self._emit(
            __event_emitter__,
            "status",
            {"description": f"{model} finished.", "done": True},
        )

        revised_notes = [
            entry["revised_prompt"]
            for entry in resolved
            if entry.get("revised_prompt")
        ]
        action_verb = "edited" if images else "generated"

        if display_mode in {"markdown", "both"} and http_entries:
            md_lines = [
                f"![{'Generated Image' if len(http_entries) == 1 else f'Generated Image {idx}'}]({entry['ref']})"
                for idx, entry in enumerate(http_entries, start=1)
            ]
            markdown_block = "\n\n".join(md_lines)
            summary = (
                f"Successfully {action_verb} {len(resolved)} image(s) using model `{model}`.\n"
                "Include the exact Markdown image tag(s) below verbatim in your reply so the user can view the image(s):\n\n"
                f"{markdown_block}"
            )
        elif http_entries:
            urls_text = ", ".join(entry["ref"] for entry in http_entries)
            summary = (
                f"Successfully {action_verb} {len(resolved)} image(s) using model `{model}`. "
                f"The image(s) have been attached to the chat. URL(s): {urls_text}"
            )
        else:
            summary = (
                f"Successfully {action_verb} {len(resolved)} image(s) using model `{model}`. "
                "The image(s) have been attached to the chat as file attachments."
            )

        if revised_notes:
            summary += f"\n\nRevised prompt: {revised_notes[0]}"
        return summary

    async def generate_image(
        self,
        prompt: str,
        model: Optional[str] = None,
        size: Optional[str] = None,
        seed: Optional[int] = None,
        __user__: Optional[dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> str:
        """
        Generate a new image from a text prompt using Tencent Cloud TokenHub WAND models.
        Supported model families: hy-image-v3.5-preview, hy-image-v3, seedream-image-v5.0-flash,
        seedream-image-v5.0-pro, seedream-image-v5.5, minimax-image-h3,
        minimax-image-h3-highspeed, wand-vega-image-flash, wand-vega-image-pro.

        :param prompt: Detailed text description of the image to generate.
        :param model: Optional WAND image model ID. Defaults to Valves configuration.
        :param size: Optional output resolution like "1024x1024" or "2048x2048".
        :param seed: Optional integer random seed for reproducibility.
        """
        chosen_model = (
            (model or "").strip()
            or self._get_user_valve(__user__, "GEN_MODEL")
            or (self.valves.DEFAULT_GEN_MODEL or "hy-image-v3.5-preview").strip()
        )
        chosen_size = _normalize_size(
            size or self._get_user_valve(__user__, "SIZE") or self.valves.DEFAULT_SIZE
        )
        user_id = (
            str(__user__.get("id") or "").strip() if isinstance(__user__, dict) else ""
        )
        return await self._run_and_emit(
            model=chosen_model,
            prompt=(prompt or "").strip(),
            images=[],
            size=chosen_size,
            seed=seed,
            __event_emitter__=__event_emitter__,
            user_id=user_id,
        )

    async def edit_image(
        self,
        prompt: str,
        model: Optional[str] = None,
        size: Optional[str] = None,
        seed: Optional[int] = None,
        image_urls: Optional[list[str]] = None,
        __user__: Optional[dict[str, Any]] = None,
        __messages__: Optional[list[dict[str, Any]]] = None,
        __event_emitter__: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> str:
        """
        Edit or restyle an existing image using Tencent Cloud TokenHub WAND models.
        If image_urls is omitted, automatically uses the latest uploaded or generated
        image from the conversation history.
        Supported model families: hy-image-v3.5-preview, seedream-image-v5.0-flash,
        seedream-image-v5.0-pro, seedream-image-v5.5, minimax-image-h3,
        minimax-image-h3-highspeed, wand-vega-image-flash, wand-vega-image-pro.

        :param prompt: Instructions describing how to modify or transform the image.
        :param model: Optional WAND image model ID. Defaults to Valves configuration.
        :param size: Optional output resolution like "1024x1024" or "2048x2048".
        :param seed: Optional integer random seed for reproducibility.
        :param image_urls: Optional explicit list of image URLs or data URIs to edit.
        """
        source_images = [
            u.strip() for u in (image_urls or []) if isinstance(u, str) and u.strip()
        ]
        if not source_images:
            source_images = _extract_latest_images(__messages__)
        if not source_images:
            return (
                "Error: No source image found to edit. Please upload an image in the "
                "chat or generate an image first."
            )

        chosen_model = (
            (model or "").strip()
            or self._get_user_valve(__user__, "EDIT_MODEL")
            or (self.valves.DEFAULT_EDIT_MODEL or "hy-image-v3.5-preview").strip()
        )
        chosen_size = _normalize_size(
            size or self._get_user_valve(__user__, "SIZE") or self.valves.DEFAULT_SIZE
        )
        user_id = (
            str(__user__.get("id") or "").strip() if isinstance(__user__, dict) else ""
        )
        resolved_sources = await asyncio.to_thread(
            lambda: [self._resolve_local_file_to_data_uri(u) for u in source_images]
        )
        return await self._run_and_emit(
            model=chosen_model,
            prompt=(prompt or "").strip(),
            images=resolved_sources,
            size=chosen_size,
            seed=seed,
            __event_emitter__=__event_emitter__,
            user_id=user_id,
        )
