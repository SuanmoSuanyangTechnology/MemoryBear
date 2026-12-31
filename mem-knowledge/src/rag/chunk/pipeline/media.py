"""Audio and video transcription pipelines."""

from __future__ import annotations

from pathlib import Path

from ....errors.model_errors import ModelFailure, ModelRole, model_error
from ....processing.recorder import media_call
from ..context import ChunkContext, ParseResult
from ..postprocessor import ZERO_WIDTH_TRANSLATION
from .base import ChunkPipeline
from .text import text_parse_result

AUDIO_EXTS = {
    ".da",
    ".wave",
    ".wav",
    ".mp3",
    ".aac",
    ".flac",
    ".ogg",
    ".aiff",
    ".au",
    ".midi",
    ".wma",
    ".realaudio",
    ".vqf",
    ".oggvorbis",
    ".ape",
}
VIDEO_EXTS = {
    ".mp4",
    ".mov",
    ".avi",
    ".flv",
    ".mpeg",
    ".mpg",
    ".webm",
    ".wmv",
    ".3gp",
    ".3gpp",
    ".mkv",
}


def _media_text(ctx: ChunkContext, text: str, role: ModelRole, message: str) -> ParseResult:
    # 空白文本不能进入全文父块构建，也不能将预览或正式解析误报为成功。
    if not isinstance(text, str) or not text.translate(ZERO_WIDTH_TRANSLATION).strip():
        raise model_error(role, ModelFailure.PROCESSING_FAILED)
    if ctx.callback:
        ctx.callback(0.8, message)
    return text_parse_result(text)


class AudioChunkPipeline(ChunkPipeline):
    def parse(self, ctx: ChunkContext) -> ParseResult:
        if Path(ctx.filename).suffix.lower() not in AUDIO_EXTS:
            raise ValueError("不支持的音频格式")
        if ctx.vision_model is None:
            raise RuntimeError("audio2text model config is unavailable")
        if ctx.callback:
            ctx.callback(0.1, "Use media model to transcribe audio.")
        # 模型按构造时绑定的 URL 读取原件，无需再写本地临时文件。
        with media_call(blocking=True):
            text, _ = ctx.vision_model.transcription(ctx.filename)
        return _media_text(ctx, text, ModelRole.AUDIO_TRANSCRIPTION, "Finish audio transcription.")


class PictureVideoChunkPipeline(ChunkPipeline):
    def parse(self, ctx: ChunkContext) -> ParseResult:
        if Path(ctx.filename).suffix.lower() not in VIDEO_EXTS:
            raise ValueError("不支持的视频格式")
        if ctx.vision_model is None:
            raise RuntimeError("video2text model config is unavailable")
        with media_call(blocking=True):
            text, _ = ctx.vision_model.chat(
                system="", history=[], gen_conf={}, video_bytes=ctx.binary, filename=ctx.filename,
            )
        return _media_text(ctx, text, ModelRole.VIDEO_UNDERSTANDING, "Finish video transcription.")


__all__ = ["AudioChunkPipeline", "PictureVideoChunkPipeline"]
