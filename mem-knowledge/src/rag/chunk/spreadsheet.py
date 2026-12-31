"""Excel 文件按实际格式选择读取器，解析、预览和问答导入共用。"""

import csv
import logging
import re
from collections.abc import Iterator, Sequence
from contextlib import closing
from io import BytesIO, StringIO
from typing import Any
from zipfile import ZipFile, is_zipfile

import xlrd
from lxml import etree
from openpyxl import Workbook, load_workbook
from xlrd.biffh import bofcodes

LOGGER = logging.getLogger(__name__)
_FILL_TYPE_ERROR = "expected <class 'openpyxl.styles.fills.Fill'>"
_STYLES_PATH = "xl/styles.xml"
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


# 仅在标准库触发单字段长度限制时读取该条记录。允许引号内换行及双引号转义。
_CSV_FIELD = re.compile(r'(?:"((?:[^"]++|"")*)"|([^,\r\n]*))(,|\r\n?|\n|\Z)')


def iter_document_csv_rows(text: str) -> Iterator[list[str]]:
    """只为文档解析处理超长字段，不改变进程共享的 csv.field_size_limit。"""
    stream = StringIO(text, newline="")
    reader = csv.reader(stream)
    while True:
        start = stream.tell()
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            if "field larger than field limit" not in str(exc):
                raise
            row = []
            while True:
                match = _CSV_FIELD.match(text, start)
                if match is None:
                    raise
                quoted, plain, separator = match.groups()
                row.append(plain if quoted is None else quoted.replace('""', '"'))
                start = match.end()
                if separator != ",":
                    break
            stream.seek(start)
            reader = csv.reader(stream)
        yield row


def is_legacy_xls(binary: bytes) -> bool:
    if not binary:
        raise ValueError("Excel 文件为空")
    kind = xlrd.inspect_format(content=binary)
    if kind == "xls":
        return True
    # 带 BOM 或前导换行的 XLSX 没有起始 ZIP 签名，仍可凭目录定位工作簿。
    if kind == "xlsx" or (kind is None and is_zipfile(BytesIO(binary))):
        return False
    # 早期 BIFF 可以没有 OLE 容器，只把带工作簿起始记录的字节交给 xlrd。
    if kind is None and int.from_bytes(binary[:2], "little") in bofcodes:
        return True
    raise ValueError("无法识别 Excel 工作簿格式")


def iter_xls_sheets(binary: bytes) -> Iterator[tuple[str, Iterator[list[Any]]]]:
    with xlrd.open_workbook(file_contents=binary) as workbook:
        for sheet in workbook.sheets():
            yield sheet.name, map(sheet.row_values, range(sheet.nrows))


def iter_excel_sheets(
    binary: bytes, *, data_only: bool,
) -> Iterator[tuple[str, Iterator[Sequence[Any]]]]:
    if is_legacy_xls(binary):
        yield from iter_xls_sheets(binary)
        return
    with closing(load_xlsx(binary, read_only=True, data_only=data_only)) as workbook:
        for sheet in workbook.worksheets:
            yield sheet.title, sheet.iter_rows(values_only=True)


def load_xlsx(binary: bytes, *, read_only: bool, data_only: bool) -> Workbook:
    try:
        return load_workbook(BytesIO(binary), read_only=read_only, data_only=data_only)
    except TypeError as exc:
        if str(exc) != _FILL_TYPE_ERROR:
            raise
        repaired = _repair_empty_fills(binary)
        if repaired is None:
            raise
        repaired_binary, count = repaired
        LOGGER.warning("修复 Excel 空填充样式后重新读取工作簿，数量=%d", count)
        return load_workbook(BytesIO(repaired_binary), read_only=read_only, data_only=data_only)


def _repair_empty_fills(binary: bytes) -> tuple[bytes, int] | None:
    """Normalize only empty fill entries, preserving their IDs and all other members."""
    with ZipFile(BytesIO(binary)) as source:
        if _STYLES_PATH not in source.namelist():
            return None
        root = etree.fromstring(
            source.read(_STYLES_PATH),
            parser=etree.XMLParser(resolve_entities=False, no_network=True),
        )
        fills = root.find(f"{{{_SPREADSHEET_NS}}}fills")
        if fills is None:
            return None
        count = 0
        for fill in fills:
            if (
                fill.tag == f"{{{_SPREADSHEET_NS}}}fill"
                and not fill.attrib
                and len(fill) == 0
                and not (fill.text or "").strip()
            ):
                etree.SubElement(
                    fill, f"{{{_SPREADSHEET_NS}}}patternFill", patternType="none"
                )
                count += 1
        if not count:
            return None
        output = BytesIO()
        with ZipFile(output, "w") as target:
            target.comment = source.comment
            for member in source.infolist():
                data = (
                    etree.tostring(root, encoding="utf-8", xml_declaration=True)
                    if member.filename == _STYLES_PATH
                    else source.read(member)
                )
                target.writestr(member, data)
        return output.getvalue(), count
