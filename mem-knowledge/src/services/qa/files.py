"""三种问答导入格式共享列名和校验规则。文件解析在调用方的工作线程内执行。"""

import csv
import io
import json
import zipfile
from datetime import timedelta
from pathlib import Path

import openpyxl
from pydantic import ValidationError

from ...api.schemas.qa_entries import QARecord
from ...errors import KnowledgeError

COLUMNS = ("问题", "答案", "相似问", "反例", "状态", "来源", "更新时间")
FIELDS = {
    "问题": "standard_question",
    "标准问": "standard_question",
    "question": "standard_question",
    "q": "standard_question",
    "答案": "standard_answer",
    "标准答案": "standard_answer",
    "answer": "standard_answer",
    "a": "standard_answer",
    "相似问": "similar_questions",
    "反例": "negative_questions",
    "negative_examples": "negative_questions",
    "negativeexamples": "negative_questions",
    "similarquestions": "similar_questions",
}
PHRASE_SEPARATOR = "#"
MAX_ROWS = 10000
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_CELLS = 64
MAX_ERRORS = 200


def issue(position, field, message):
    return {"position": position, "field": field, "message": message}


def _strings(value):
    if isinstance(value, list):
        return [x for x in value if not isinstance(x, str) or x.strip()]
    if not isinstance(value, str):
        return value
    if value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return _strings(parsed)
        except ValueError:
            pass
    return [q.strip() for q in value.split(PHRASE_SEPARATOR) if q.strip()]


def _key(value):
    key = str(value).strip().lower()
    return FIELDS.get(key, key)


def _table(rows):
    header = None
    for pos, row in rows:
        if not any(str(v).strip() for v in row if v is not None):
            continue
        if len(row) > MAX_CELLS:
            raise ValueError("表格列数超出上限")
        if header is None:
            header = [_key(cell) for cell in row]
            if not {"standard_question", "standard_answer"}.issubset(header):
                raise ValueError("缺少问题或答案列")
            for field in QARecord.model_fields:
                if header.count(field) > 1:
                    raise ValueError("列名重复")
            continue
        if len(row) > len(header) and any(row[len(header) :]):
            yield pos, None
            continue
        source = {}
        for name, value in zip(header, row, strict=False):
            if name in QARecord.model_fields and value is not None and value != "":
                text = str(value)
                if text.startswith("'") and text[1:2] in ("=", "+", "-", "@", "'"):
                    text = text[1:]
                source[name] = text
        yield pos, source


def _csv_rows(data):
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    while True:
        pos = reader.line_num + 1
        try:
            row = next(reader)
        except StopIteration:
            return
        yield pos, row


def _rows(ext, data):
    if ext == ".json":
        items = json.loads(data.decode("utf-8-sig"))
        if not isinstance(items, list):
            raise ValueError("JSON 须为对象数组")
        yield from enumerate(items, 1)
    elif ext == ".csv":
        yield from _table(_csv_rows(data))
    else:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(f.file_size for f in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise KnowledgeError.from_code("KB_HTTP_TOO_LARGE")
        book = openpyxl.load_workbook(
            io.BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
        try:
            sheet = book.worksheets[0]
            if (sheet.max_column or 0) > MAX_CELLS or (sheet.max_row or 0) > MAX_ROWS + 1:
                raise ValueError("工作表过大")
            yield from _table(enumerate(sheet.values, 1))
        finally:
            book.close()


def _parse(row):
    if not isinstance(row, dict):
        raise ValueError("应为一行问答或 JSON 对象")
    fields = {}
    for k, v in row.items():
        key = _key(k)
        if key in fields:
            raise ValueError("字段重复")
        if key in {"similar_questions", "negative_questions"}:
            v = _strings(v)
        # 原型按新增条目处理，忽略导出表中的启停状态和审计字段。
        if key not in QARecord.model_fields or key == "is_enabled":
            continue
        fields[key] = v
    return QARecord.model_validate(fields)


def parse_file(filename, data):
    ext = Path(filename).suffix.lower()
    if ext not in {".csv", ".xlsx", ".json"}:
        raise KnowledgeError.from_code("KB_QA_IMPORT_FILE_TYPE_UNSUPPORTED", status_code=415)
    rows, errors = [], []
    invalid = 0
    try:
        for index, (pos, raw) in enumerate(_rows(ext, data), 1):
            if index > MAX_ROWS:
                raise KnowledgeError.from_code("KB_HTTP_TOO_LARGE")
            try:
                content = _parse(raw)
                rows.append({"position": pos, "content": content.model_dump()})
            except (ValidationError, ValueError) as exc:
                invalid += 1
                if len(errors) >= MAX_ERRORS:
                    continue
                if isinstance(exc, ValidationError):
                    err = exc.errors(include_input=False, include_url=False)[0]
                    field = ".".join(map(str, err["loc"])) or "row"
                    msg = {
                        "standard_question": "问题为必填项",
                        "standard_answer": "答案为必填项",
                    }.get(field, "字段格式错误")
                else:
                    field, msg = "row", str(exc)
                failed = issue(pos, field, msg)
                if isinstance(raw, dict):
                    question = next(
                        (v for k, v in raw.items() if _key(k) == "standard_question"), ""
                    )
                    failed["question"] = (
                        str(question or "")
                        .strip()[:200]
                        .replace("\x00", "")
                        .encode("utf-8", "replace")
                        .decode()
                    )
                errors.append(failed)
    except KnowledgeError:
        raise
    except (
        ValueError,
        IndexError,
        KeyError,
        TypeError,
        csv.Error,
        zipfile.BadZipFile,
        OSError,
        SyntaxError,
        RuntimeError,
        openpyxl.utils.exceptions.InvalidFileException,
    ):
        # 表格损坏、错误编码、XML 解析失败等均属于文件校验失败，不回显文件内容。
        return [], 1, [issue(1, "row", "无法读取文件，请检查格式、表头、编码和大小")]
    if not rows and not invalid:
        return [], 1, [issue(1, "row", "文件中没有问答数据")]
    return rows, invalid, errors


def _multiple(values):
    if any(PHRASE_SEPARATOR in v or v.startswith("[") for v in values):
        return json.dumps(values, ensure_ascii=False)
    return PHRASE_SEPARATOR.join(values)


def _cell(value):
    return "'" + value if value.startswith(("=", "+", "-", "@", "'", "\t", "\r", "\n")) else value


def csv_block(rows, *, header=False):
    out = io.StringIO(newline="")
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    if header:
        out.write("\ufeff")
        writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(
            map(
                _cell,
                (
                    row["standard_question"],
                    row["standard_answer"],
                    _multiple(row["similar_questions"]),
                    _multiple(row["negative_questions"]),
                    "已启用" if row["is_enabled"] else "已禁用",
                    row["source"],
                    (row["updated_at"] + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        )
    return out.getvalue().encode("utf-8")
