"""MinerU V3 parser producing service-owned structured Markdown blocks."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString

from ..context import (
    ChunkContext,
    ImageVisionScope,
    ParsedBlock,
    ParsedBlockType,
    ParseResult,
    is_embedded_image_vision_enabled,
)
from ..preprocessor import safe_log_target
from .base import DocumentParser
from .image_storage import StoredMinerUImageAsset, cleanup_mineru_v3_images, store_mineru_v3_image
from .mineru_v3_client import MinerUV3Client, MinerUV3Image
from .structured_markdown import IMAGE_PATTERN, StructMarkdownParser

LOGGER = logging.getLogger(__name__)


class MinerUV3Parser(DocumentParser):
    def __init__(self, client: MinerUV3Client | None = None) -> None:
        self.client = client or MinerUV3Client()

    def parse(self, ctx: ChunkContext) -> ParseResult:
        embedded_vision = is_embedded_image_vision_enabled(ctx.parser_config)
        result = self.client.parse(
            file_name=ctx.filename,
            binary=self._read_binary(ctx),
            start_page_id=ctx.from_page,
            end_page_id=ctx.to_page,
            callback=ctx.callback,
            return_images=embedded_vision,
        )
        blocks = StructMarkdownParser().parse_text(
            result.markdown,
            normalize_escaped_structure=True,
        )
        preview = ctx.kwargs.get("preview", False)
        assets = {}
        if embedded_vision:
            assets = self._process_images(ctx, blocks, result.images, preview=preview)
        # A GET preview must not persist or retire derived image assets.
        if not preview:
            if None not in assets.values():
                retained_file_ids = {
                    asset.file_id for asset in assets.values() if asset is not None
                }
                self._cleanup_stale_image_assets(ctx, retained_file_ids)
            else:
                LOGGER.warning("MinerU stale image cleanup skipped after incomplete asset storage")
        return ParseResult(
            blocks=blocks,
            merge_strategy="blocks",
            markdown_preprocess_profile="mineru",
            structured_markdown_stream=True,
        )

    def parse_markdown(self, ctx) -> str:
        return self.client.parse_to_markdown(
            ctx.filename,
            self._read_binary(ctx),
            ctx.from_page,
            ctx.to_page,
            ctx.callback,
        )

    @staticmethod
    def _read_binary(ctx) -> bytes:
        if ctx.binary is not None:
            return ctx.binary
        return Path(ctx.filename).read_bytes()

    def _process_images(
        self,
        ctx: ChunkContext,
        blocks: list[ParsedBlock],
        images: dict[str, MinerUV3Image],
        *,
        preview: bool,
    ) -> dict[str, StoredMinerUImageAsset | None]:
        assets: dict[str, StoredMinerUImageAsset | None] = {}

        def save_image(source: str) -> StoredMinerUImageAsset | None:
            if source not in assets:
                image = images.get(Path(source).name)
                if image is None:
                    LOGGER.warning(
                        "MinerU 未返回 Markdown 引用的图片 document_id=%s source_type=%s",
                        ctx.kwargs.get("document_id"),
                        safe_log_target(source),
                    )
                    assets[source] = None
                else:
                    assets[source] = self._store_image_asset(ctx, source, image)
            return assets[source]

        for block in blocks:
            if block.type is ParsedBlockType.IMAGE:
                block.image_vision_scope = ImageVisionScope.EMBEDDED
                source = str(block.metadata.get("src") or "")
                if (image := images.get(Path(source).name)) is not None:
                    block.image = image.image
                if not preview and (asset := save_image(source)) is not None:
                    alt = str(block.metadata.get("alt") or "")
                    block.content = f"![{alt}]({asset.download_url})"
                    block.metadata["src"] = asset.download_url
                    block.metadata["asset_file_id"] = str(asset.file_id)
            elif (
                block.type is ParsedBlockType.TABLE and not preview and "images/" in block.content
            ):
                block.content = self._rewrite_table_images(block.content, save_image)
        return assets

    @staticmethod
    def _store_image_asset(
        ctx: ChunkContext, source: str, image: MinerUV3Image
    ) -> StoredMinerUImageAsset | None:
        try:
            return store_mineru_v3_image(
                mineru_image=image,
                tenant_id=ctx.kwargs.get("tenant_id"),
                workspace_id=ctx.kwargs.get("workspace_id"),
                document_id=ctx.kwargs.get("document_id"),
                source_file_id=ctx.kwargs.get("source_file_id"),
                source_file_name=ctx.kwargs.get("source_file_name") or ctx.filename,
                source_src=source,
                runtime=ctx.kwargs.get("runtime"),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("MinerU 图片保存失败 error_type=%s", type(exc).__name__)
            return None

    @staticmethod
    def _rewrite_table_images(
        content: str, save_image: Callable[[str], StoredMinerUImageAsset | None]
    ) -> str:
        table = BeautifulSoup(content, "html.parser")
        changed = False
        image_prefixes = ("images/", "./images/")
        for tag in table.select("td img[src], th img[src]"):
            source = str(tag["src"])
            if not source.startswith(image_prefixes):
                continue
            if (asset := save_image(source)) is not None:
                tag["src"] = asset.download_url
            else:
                tag.replace_with(str(tag.get("alt") or ""))
            changed = True

        # HTML 表格内的 Markdown 图片需要转换为 img 标签才能在单元格中显示。
        for node in table.find_all(string=IMAGE_PATTERN):
            if type(node) is not NavigableString:
                continue
            parent = node.find_parent(["td", "th", "code", "pre"])
            if parent is None or parent.name not in {"td", "th"}:
                continue
            text = str(node)
            parts = []
            end = 0
            for match in IMAGE_PATTERN.finditer(text):
                alt, source = match.groups()
                if not source.startswith(image_prefixes):
                    continue
                parts.append(text[end : match.start()])
                asset = save_image(source)
                if asset is not None:
                    tag = table.new_tag("img", attrs={"src": asset.download_url, "alt": alt})
                    parts.append(tag)
                else:
                    parts.append(alt)
                end = match.end()
            if end:
                node.replace_with(*parts, text[end:])
                changed = True
        return str(table) if changed else content

    @staticmethod
    def _cleanup_stale_image_assets(ctx, retained_file_ids: set[uuid.UUID]) -> None:
        try:
            document_id = uuid.UUID(str(ctx.kwargs.get("document_id")))
        except (TypeError, ValueError):
            return
        try:
            cleanup_mineru_v3_images(
                document_id,
                retained_file_ids,
                runtime=ctx.kwargs.get("runtime"),
            )
        except Exception as exc:  # noqa: BLE001 - stale cleanup is best effort.
            LOGGER.warning(
                "MinerU stale image cleanup failed error_type=%s",
                type(exc).__name__,
            )


__all__ = ["MinerUV3Parser"]
