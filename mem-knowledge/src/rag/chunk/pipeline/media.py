"""Audio and video transcription pipelines."""

from __future__ import annotations

import copy
import os
import tempfile
from pathlib import Path

from ..context import ChunkContext, ParseResult
from ..tokenization import set_chunk_content
from .base import ChunkPipeline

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


class AudioChunkPipeline(ChunkPipeline):
    def parse(self, ctx: ChunkContext) -> ParseResult:
        binary = ctx.binary if ctx.binary is not None else Path(ctx.filename).read_bytes()
        extension = Path(ctx.filename).suffix.lower()
        if extension not in AUDIO_EXTS:
            raise RuntimeError(f"Extension {extension} is not supported yet.")
        temporary_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as temporary:
                temporary.write(binary)
                temporary_path = temporary.name
            model = ctx.vision_model
            if model is None:
                raise RuntimeError("audio2text model config is unavailable")
            self._callback(ctx, 0.1, "Use media model to transcribe audio.")
            transcription, _tokens = model.transcription(temporary_path)
            if not transcription or not transcription.strip():
                self._callback(ctx, -1, "音频转写未返回有效文本。")
                return ParseResult(direct_result=[], append_embed=False)
            document = copy.deepcopy(ctx.doc)
            set_chunk_content(document, transcription)
            result = [document]
            self._callback(ctx, 0.8, "Finish audio transcription.")
        except Exception as exc:
            self._callback(ctx, -1, f"音频转写失败：{type(exc).__name__}")
            raise
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.unlink(temporary_path)
        return ParseResult(direct_result=result, append_embed=False)

    @staticmethod
    def _callback(ctx: ChunkContext, progress: float, message: str) -> None:
        if ctx.callback:
            ctx.callback(progress, message)


class PictureVideoChunkPipeline(ChunkPipeline):
    def parse(self, ctx: ChunkContext) -> ParseResult:
        binary = ctx.binary if ctx.binary is not None else Path(ctx.filename).read_bytes()
        extension = Path(ctx.filename).suffix.lower()
        if extension not in VIDEO_EXTS:
            raise RuntimeError(f"Extension {extension} is not supported yet.")
        try:
            model = ctx.vision_model
            if model is None:
                raise RuntimeError("video2text model config is unavailable")
            answer, _tokens = model.chat(
                system="",
                history=[],
                gen_conf={},
                video_bytes=binary,
                filename=ctx.filename,
            )
            if not answer or not answer.strip():
                self._callback(ctx, -1, "视频理解未返回有效文本。")
                return ParseResult(direct_result=[], append_embed=False)
            document = copy.deepcopy(ctx.doc)
            document["doc_type_kwd"] = "video"
            set_chunk_content(document, answer)
            result = [document]
            self._callback(ctx, 0.8, "Finish video transcription.")
        except Exception as exc:
            self._callback(ctx, -1, f"视频理解失败：{type(exc).__name__}")
            raise
        return ParseResult(direct_result=result, append_embed=False)

    @staticmethod
    def _callback(ctx: ChunkContext, progress: float, message: str) -> None:
        if ctx.callback:
            ctx.callback(progress, message)


__all__ = ["AudioChunkPipeline", "PictureVideoChunkPipeline"]
