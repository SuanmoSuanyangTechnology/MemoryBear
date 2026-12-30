"""知识库普通文档上传策略。"""

from error_core.codes import BizCode
from error_core.knowledge_upload import (
    DOCUMENT_UPLOAD_EXTENSIONS,
    InvalidUploadFilename,
    validate_document_upload_filename,
)

from ..errors import KnowledgeError

__all__ = ["DOCUMENT_UPLOAD_EXTENSIONS", "validate_document_upload_extension"]


def validate_document_upload_extension(filename: str) -> str:
    """返回通过上传校验的小写文件后缀。"""
    try:
        extension = validate_document_upload_filename(filename)
    except InvalidUploadFilename:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", response_code=BizCode.INVALID_PARAMETER) from None
    except ValueError as exc:
        raise KnowledgeError.from_code(
            "KB_FILE_FORMAT_UNSUPPORTED",
            diagnostic="file.filename: unsupported extension",
        ) from exc
    return extension
