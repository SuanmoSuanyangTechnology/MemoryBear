"""问答型知识库的管理端输入。手工录入与导入使用相同的内容校验。"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from ...rag.faq.contracts import FAQContent


class QAInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class QAConfig(QAInput):
    index_mode: Literal["question_only", "question_answer"]
    question_index_mode: Literal["separate", "combined"]


QA_DEFAULTS = QAConfig(index_mode="question_only", question_index_mode="separate")
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Question = Annotated[RequiredText, Field(max_length=200)]
Version = Annotated[int, Field(ge=1, strict=True, le=2**63 - 1)]
ImportMode = Literal["append", "replace"]


def normalized(value: str) -> str:
    return value.strip().casefold()


def checked_text(value: str) -> str:
    if "\x00" in value or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("文本含无效字符")
    return value


class QAContent(QAInput):
    standard_question: Question
    standard_answer: RequiredText
    similar_questions: list[RequiredText] = Field(default_factory=list)
    negative_questions: list[RequiredText] = Field(default_factory=list)
    is_enabled: StrictBool = True

    @model_validator(mode="after")
    def relationships(self) -> Self:
        FAQContent(
            standard_question=checked_text(self.standard_question),
            answers=[checked_text(self.standard_answer)],
            similar_questions=[checked_text(q) for q in self.similar_questions],
            negative_questions=[checked_text(q) for q in self.negative_questions],
        )
        return self


class ExpectedVersion(QAInput):
    expected_row_version: Version


class QAEdit(ExpectedVersion):
    standard_question: Question | None = None
    standard_answer: RequiredText | None = None
    similar_questions: list[RequiredText] | None = None
    negative_questions: list[RequiredText] | None = None
    is_enabled: StrictBool | None = None

    @model_validator(mode="after")
    def require_change(self) -> Self:
        keys = self.model_fields_set - {"expected_row_version"}
        if not keys or any(getattr(self, key) is None for key in keys):
            raise ValueError("至少提交一个有效字段，清空问法请传 []")
        return self


class QAEnabled(ExpectedVersion):
    is_enabled: StrictBool


class QAConfirmImport(QAInput):
    preview_id: UUID
    mode: ImportMode
    base_version: Version
    idempotency_key: UUID
