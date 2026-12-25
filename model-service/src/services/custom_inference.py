"""OpenAI 兼容专用连接的文本重排、图像、视频和语音转写。"""

from __future__ import annotations

import asyncio
import base64
import math
import mimetypes
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
from redbear_model import (
    InvalidProviderResponseError,
    MediaProviderError,
    MediaUsage,
    ModelTaskFailedError,
    ResolvedModelConfig,
)
from redbear_model.media_contracts import validate_media_url
from redbear_model.runtime.client_pool import ModelClientPool

from ..schemas.invoke_schema import (
    ASRParams,
    ImageParams,
    MediaInlineRef,
    MediaRef,
    RerankParams,
    VideoParams,
)

_VIDEO_PENDING = ("queued", "in_progress", "running")
_VIDEO_DONE = ("completed", "succeeded")


def _ranked(rows: object, count: int) -> dict[str, Any]:
    if not isinstance(rows, list) or not rows:
        raise InvalidProviderResponseError("rerank", "missing results")
    results = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidProviderResponseError("rerank", "invalid result")
        index, score = row.get("index"), row.get("relevance_score")
        if type(index) is not int or not 0 <= index < count or index in seen:
            raise InvalidProviderResponseError("rerank", "invalid index")
        if type(score) not in (int, float) or not -math.inf < score < math.inf:
            raise InvalidProviderResponseError("rerank", "invalid score")
        seen.add(index)
        results.append({"index": index, "relevance_score": score})
    return {"results": results}


async def _upload(client: httpx.AsyncClient, ref: MediaRef, kind: str) -> tuple[str, bytes, str]:
    """单独匿名读取参考文件，模型凭据只在后续提交时使用。"""
    if isinstance(ref, MediaInlineRef):
        data = base64.b64decode(ref.data_b64, validate=True)
        mime = ref.mime
    else:
        url = validate_media_url(ref.url)
        response = await client.get(url, extensions={"media_input": True})
        if not response.is_success or not response.content:
            raise MediaProviderError("media.download")
        data = response.content
        mime = ref.mime or response.headers.get("content-type", "").split(";")[0]
        if not mime or mime == "application/octet-stream":
            mime = mimetypes.guess_type(urlsplit(url).path)[0] or ""
    mime = mime.lower()
    if not re.fullmatch(rf"{kind}/[a-z0-9.+-]+", mime):
        raise MediaProviderError("media.content_type")
    ext = {"audio/mpeg": ".mp3", "audio/x-wav": ".wav", "audio/mp4": ".m4a"}.get(mime)
    return kind + (ext or mimetypes.guess_extension(mime) or "." + mime.split("/")[1]), data, mime


def _check_echo(value: object, key: str) -> None:
    if isinstance(value, str) and (value == key or (len(key) >= 8 and key in value)):
        raise InvalidProviderResponseError("custom.inference", "credential in response")


def _output_url(value: object, key: str) -> str:
    _check_echo(value, key)
    if not isinstance(value, str):
        raise InvalidProviderResponseError("media", "missing URL")
    try:
        return validate_media_url(value)
    except ValueError as exc:
        raise InvalidProviderResponseError("media", "invalid URL") from exc


async def _image_result(data: object, key: str) -> dict[str, Any]:
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise InvalidProviderResponseError("image", "expected one image")
    item = data[0]
    if item.get("url"):
        return {"data": [{"url": _output_url(item["url"], key)}]}
    encoded = item.get("b64_json")
    _check_echo(encoded, key)
    if not isinstance(encoded, str) or not encoded:
        raise InvalidProviderResponseError("image", "missing image data")
    try:
        await asyncio.to_thread(base64.b64decode, encoded, validate=True)
    except ValueError as exc:
        raise InvalidProviderResponseError("image", "invalid base64") from exc
    return {"data": [{"b64_json": encoded}]}


class _Connection:
    def __init__(self, config: ResolvedModelConfig, client: httpx.AsyncClient) -> None:
        if config.protocol != "openai" or config.is_legacy_channel or not config.base_url:
            raise ValueError("Missing custom OpenAI connection")
        self.client = client
        self.base = config.base_url.rstrip("/")
        self.model = config.model_name
        self.key = config.api_key.get_secret_value()

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self.client.request(
            method,
            self.base + path,
            headers={"Authorization": f"Bearer {self.key}"},
            **kwargs,
        )
        if not response.is_success:
            raise MediaProviderError("custom.inference", status_code=response.status_code)
        return response

    async def json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = await self.request(method, path, **kwargs)
        try:
            body = response.json()
        except ValueError as exc:
            raise InvalidProviderResponseError("custom.inference", "invalid JSON") from exc
        if not isinstance(body, dict) or body.get("error") is not None:
            raise InvalidProviderResponseError("custom.inference", "invalid response")
        return body

    async def generate(
        self,
        params: ImageParams | VideoParams,
        *,
        poll_interval_s: float,
        poll_timeout_s: float,
        submit_only: bool,
    ) -> dict[str, Any]:
        image = isinstance(params, ImageParams)
        fields = {"model": self.model, "prompt": params.prompt}
        size = params.size if image else params.resolution
        if size is not None:
            fields["size"] = size
        if image and params.reference_image is None:
            result = await self.json("POST", "/images/generations", json={**fields, "n": 1})
            return await _image_result(result.get("data"), self.key)

        files: dict[str, Any] = {k: (None, v) for k, v in fields.items()}
        if params.reference_image is not None:
            files["image" if image else "input_reference"] = await _upload(
                self.client, params.reference_image, "image"
            )
        if image:
            result = await self.json("POST", "/images/edits", files=files)
            return await _image_result(result.get("data"), self.key)

        job = await self.json("POST", "/videos", files=files)
        task_id = job.get("id")
        _check_echo(task_id, self.key)
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
            raise InvalidProviderResponseError("video", "invalid task id")
        if submit_only:
            if job.get("status") not in _VIDEO_PENDING + _VIDEO_DONE:
                raise ModelTaskFailedError("video")
            return {"id": task_id}
        async with asyncio.timeout(poll_timeout_s):
            return await self.video_result(task_id, job, poll_interval_s)

    async def video_result(
        self, task_id: str, job: dict[str, Any], poll_interval_s: float
    ) -> dict[str, Any]:
        path = f"/videos/{task_id}"
        while True:
            status = job.get("status")
            if job.get("id", task_id) != task_id:
                raise InvalidProviderResponseError("video", "task id mismatch")
            if status in _VIDEO_DONE:
                break
            if status not in _VIDEO_PENDING:
                raise ModelTaskFailedError("video")
            await asyncio.sleep(poll_interval_s)
            job = await self.json("GET", path)
        content = job.get("content")
        url = content.get("video_url") if isinstance(content, dict) else None
        url = url or job.get("video_url") or job.get("url")
        if url is None:
            response = await self.request("GET", path + "/content")
            mime = response.headers.get("content-type", "").split(";")[0]
            if mime not in ("video/mp4", "application/octet-stream") or not response.content:
                raise InvalidProviderResponseError("video", "missing MP4")
            encoded = await asyncio.to_thread(base64.b64encode, response.content)
            url = "data:video/mp4;base64," + encoded.decode("ascii")
        else:
            url = _output_url(url, self.key)
        return {"id": task_id, "status": "succeeded", "content": {"video_url": url}}


async def invoke_custom(
    config: ResolvedModelConfig,
    params: RerankParams | ASRParams | ImageParams | VideoParams,
    *,
    client_pool: ModelClientPool | None,
    poll_interval_s: float = 1,
    poll_timeout_s: float = 600,
    submit_only: bool = False,
) -> dict[str, Any]:
    pool = client_pool or ModelClientPool(config.runtime)
    try:
        conn = _Connection(config, pool.custom_clients().async_client)
        if isinstance(params, RerankParams):
            body = params.model_dump(include={"query", "documents", "top_n"}, exclude_none=True)
            result = await conn.json("POST", "/rerank", json={"model": conn.model, **body})
            return _ranked(result.get("results"), len(params.documents or []))
        if isinstance(params, ASRParams):
            audio = await _upload(conn.client, params.audio, "audio")
            result = await conn.json(
                "POST", "/audio/transcriptions", files={"model": (None, conn.model), "file": audio}
            )
            text = result.get("text")
            _check_echo(text, conn.key)
            if not isinstance(text, str):
                raise InvalidProviderResponseError("asr", "missing text")
            return {"text": text, "tracks": [], "usage": MediaUsage().model_dump()}
        return await conn.generate(
            params,
            poll_interval_s=poll_interval_s,
            poll_timeout_s=poll_timeout_s,
            submit_only=submit_only,
        )
    finally:
        if client_pool is None:
            await pool.aclose()
