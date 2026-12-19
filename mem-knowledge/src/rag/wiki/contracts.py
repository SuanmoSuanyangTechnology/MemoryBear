"""Wiki 模型输出结构与局部容错。引用范围由各调用阶段核对。"""

import logging
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, OnErrorOmit, ValidationError, field_validator

from .config import TAXONOMY_TYPE_LABELS, normalize_name
from .ontology import OntologyType

logger = logging.getLogger(__name__)


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TypeEvidence(Output):
    source_ref: str
    quote: str = Field(min_length=1, max_length=300)


class Candidate(Output):
    semantic_type: OntologyType
    type_evidence: list[TypeEvidence] = Field(min_length=1, max_length=4)
    name: str = Field(min_length=1, max_length=400)
    aliases: list[str] = Field(default_factory=list)
    scope: str = Field(min_length=1, max_length=2000)
    description: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class LocalIdentityDecision(Output):
    decision: Literal["same_object", "different_objects", "insufficient"]
    preferred: Literal["left", "right"] | None = None
    left_label: str | None = Field(default=None, max_length=70)
    right_label: str | None = Field(default=None, max_length=70)


class IdentityEvidenceReview(LocalIdentityDecision):
    evidence_quote: str | None = Field(default=None, max_length=300)


class Candidates(Output):
    candidates: list[Candidate]

    @field_validator("candidates", mode="wrap")
    @classmethod
    def keep_valid_candidates(cls, value, handler):
        try:
            return handler(value)
        except ValidationError as exc:
            if not isinstance(value, list):
                raise
            # 全部损坏时保留原始字段错误给模型修复。明确的空列表不会进入此分支。
            invalid = {e["loc"][0] for e in exc.errors(include_input=False) if e["loc"]}
            if not invalid or len(invalid) == len(value):
                raise
            logger.warning("Wiki 跳过结构无效的候选 skipped=%s", len(invalid))
            return handler([item for i, item in enumerate(value) if i not in invalid])


class Fact(Output):
    text: str = Field(min_length=1)
    qualifiers: list[str]
    source_refs: list[str] = Field(min_length=1)


class SummaryPoint(Output):
    text: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class DocumentSummary(Output):
    summary_line: str = Field(min_length=1)
    summary_markdown: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class TopicMaterials(Output):
    topic_ref: str
    facts: list[Fact]


class Materials(Output):
    topics: list[TopicMaterials]
    summary_points: list[SummaryPoint]
    document_summary: DocumentSummary | None


class PageContent(Output):
    summary: str = Field(min_length=1)
    content_markdown: str = Field(min_length=1)
    used_fact_refs: list[str] = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class CompactItem(Output):
    text: str = Field(min_length=1)
    qualifiers: list[str] = Field(default_factory=list)
    source_item_refs: list[str] = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class Compacted(Output):
    items: list[CompactItem]
    covered_item_refs: list[str] = Field(default_factory=list)
    omitted_item_refs: list[str] = Field(default_factory=list)


class TopicCitations(Output):
    topic_ref: str
    source_refs: list[str]


class Citations(Output):
    topics: list[OnErrorOmit[TopicCitations]] = Field(default_factory=list)
    new_candidates: list[OnErrorOmit[Candidate]] = Field(default_factory=list)


class SummaryPoints(Output):
    summary_points: list[SummaryPoint]


class IdentityMatch(Output):
    candidate_ref: str
    page_ref: str | None = None


class IdentityMatches(Output):
    matches: list[OnErrorOmit[IdentityMatch]]


class FolderAssignment(Output):
    topic_ref: str
    category_path: list[str] = Field(max_length=2)


class ModelFolderAssignment(FolderAssignment):
    """只清洗模型生成的路径，手工应用的目录计划仍使用严格的 FolderAssignment。"""

    @field_validator("category_path", mode="before")
    @classmethod
    def clean_path(cls, value):
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return value
        path = []
        seen = set()
        for part in value:
            if not isinstance(part, str):
                continue
            for label in re.split(r"[/／|｜\r\n]", part):
                label = label.strip().strip("\"'“”‘’[]（）()").strip()
                key = normalize_name(label)
                if (not key or max(len(label), len(key)) > 200
                        or key in TAXONOMY_TYPE_LABELS or key in seen):
                    continue
                path.append(label)
                seen.add(key)
                if len(path) == 2:
                    return path
        if value and not path:
            raise ValueError("目录没有可用层级")
        return path


class FolderAssignments(Output):
    assignments: list[OnErrorOmit[ModelFolderAssignment]]


class EvidencePage(Output):
    summary: str = Field(min_length=1)
    content_markdown: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)
