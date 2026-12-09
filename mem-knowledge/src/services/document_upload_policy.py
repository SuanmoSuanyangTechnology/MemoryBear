"""知识库普通文档上传策略。"""

from os.path import splitext

from ..errors import KnowledgeError

DOCUMENT_UPLOAD_EXTENSIONS = (
    # 文档、演示和表格
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv",
    # 文本、网页和结构化数据
    ".txt", ".md", ".markdown", ".htm", ".html", ".json", ".jsonl", ".ldjson",
    # 图片
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    # 音频和视频
    ".mp3", ".wav", ".mp4", ".mov",
)


def validate_document_upload_extension(filename: str) -> str:
    """返回通过上传校验的小写文件后缀。"""
    extension = splitext(filename)[1].lower()
    if extension not in DOCUMENT_UPLOAD_EXTENSIONS:
        raise KnowledgeError.from_code(
            "KB_FILE_FORMAT_UNSUPPORTED",
            diagnostic="file.filename: unsupported extension",
        )
    return extension
