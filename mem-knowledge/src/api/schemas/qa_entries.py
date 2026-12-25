"""问答型知识库的管理端输入。手填标准问限制 200 字，导入接收前端解析的条目。"""

from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator


class QAInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class QAConfig(QAInput):
    index_mode: Literal["question_only", "question_answer"]
    question_index_mode: Literal["separate", "combined"]


QA_DEFAULTS = QAConfig(index_mode="question_only", question_index_mode="separate")
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Question = Annotated[RequiredText, Field(max_length=200)]
ImportMode = Literal["append", "replace"]


def normalized(value: str) -> str:
    return value.strip().casefold()


def checked_text(value: str) -> str:
    if "\x00" in value or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("文本含无效字符")
    return value


class QARecord(QAInput):
    standard_question: RequiredText
    standard_answer: RequiredText
    similar_questions: list[RequiredText] = Field(default_factory=list)
    negative_questions: list[RequiredText] = Field(default_factory=list)
    is_enabled: StrictBool = True

    @model_validator(mode="after")
    def normalize_phrases(self) -> Self:
        checked_text(self.standard_question)
        checked_text(self.standard_answer)
        # 标签在组内去重。相似问和反例分别维护，允许两组出现相同内容。
        self.similar_questions = list(dict.fromkeys(map(checked_text, self.similar_questions)))
        self.negative_questions = list(dict.fromkeys(map(checked_text, self.negative_questions)))
        return self


class QAContent(QARecord):
    standard_question: Question


class EntryChange(QAInput):
    @model_validator(mode="before")
    @classmethod
    def legacy_fields(cls, value):
        # 滚动发布时兼容仍携带旧字段的页面，新契约不再要求版本。
        if isinstance(value, dict) and "expected_row_version" in value:
            return {k: v for k, v in value.items() if k != "expected_row_version"}
        return value


class QAEdit(EntryChange):
    standard_question: Question | None = None
    standard_answer: RequiredText | None = None
    similar_questions: list[RequiredText] | None = None
    negative_questions: list[RequiredText] | None = None
    is_enabled: StrictBool | None = None

    @model_validator(mode="after")
    def require_change(self) -> Self:
        if not self.model_fields_set or any(
            getattr(self, k) is None for k in self.model_fields_set
        ):
            raise ValueError("至少提交一个有效字段，清空问法请传 []")
        return self


class QAEnabled(EntryChange):
    is_enabled: StrictBool


class QAImportItem(QAInput):
    source_position: int = Field(ge=1, strict=True, description="原文件行号或 JSON 条目序号")
    standard_question: RequiredText
    standard_answer: RequiredText
    similar_questions: list[RequiredText] = Field(default_factory=list)
    negative_questions: list[RequiredText] = Field(default_factory=list)


class QAImportRequest(QAInput):
    mode: ImportMode
    items: list[QAImportItem] = Field(min_length=1, max_length=10_000)
    file_name: str = Field(default="批量导入", max_length=512)
    idempotency_key: UUID = Field(default_factory=uuid4)
