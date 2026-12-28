"""Writable Knowledge-owned ORM models."""

from ...parser_configuration.schema import validate_schema
from .chunk import Chunk
from .chunk_jobs import ChunkCleanup, ChunkIndexBuild
from .document import Document
from .document_processing import DocumentProcessingRun, DocumentProcessingStage
from .file import FILE_ROLE_DERIVED_IMAGE, FILE_ROLE_SOURCE, File, FileCleanup, UploadFingerprint
from .knowledge import Knowledge, KnowledgeType, ParserType, PermissionType
from .knowledge_metadata import KnowledgeMetadata, KnowledgeMetadataBinding
from .knowledge_share import KnowledgeShare
from .parser_config import DocumentParserConfig, KnowledgeParserConfig
from .qa import QAEntry, QAJob, QASettings
from .wiki import (
    WikiDocumentPageTask,
    WikiDocumentState,
    WikiFolder,
    WikiPage,
    WikiPageLink,
    WikiPageSource,
)
from .wiki_faq import WikiFAQ, WikiFAQGenerationJob, WikiPageVersion
from .wiki_faq_import import WikiFAQImportJob

__all__ = [
    "QAEntry",
    "QAJob",
    "QASettings",
    "Chunk",
    "ChunkCleanup",
    "ChunkIndexBuild",
    "WikiFAQImportJob",
    "WikiFAQ",
    "WikiFAQGenerationJob",
    "WikiPageVersion",
    "WikiFolder",
    "WikiPage",
    "WikiPageSource",
    "WikiPageLink",
    "WikiDocumentState",
    "WikiDocumentPageTask",
    "FILE_ROLE_DERIVED_IMAGE",
    "FILE_ROLE_SOURCE",
    "Document",
    "DocumentProcessingRun",
    "DocumentProcessingStage",
    "DocumentParserConfig",
    "KnowledgeParserConfig",
    "File",
    "FileCleanup",
    "UploadFingerprint",
    "Knowledge",
    "KnowledgeMetadata",
    "KnowledgeMetadataBinding",
    "KnowledgeShare",
    "KnowledgeType",
    "ParserType",
    "PermissionType",
]

validate_schema()
