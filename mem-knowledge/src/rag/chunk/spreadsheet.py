"""Excel 文件按实际格式选择读取器，解析、预览和问答导入共用。"""

import logging
from collections.abc import Iterator, Sequence
from contextlib import closing
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import xlrd
from lxml import etree
from openpyxl import Workbook, load_workbook

LOGGER = logging.getLogger(__name__)
_FILL_TYPE_ERROR = "expected <class 'openpyxl.styles.fills.Fill'>"
_STYLES_PATH = "xl/styles.xml"
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def is_legacy_xls(binary: bytes) -> bool:
    if not binary:
        raise ValueError("Excel 文件为空")
    kind = xlrd.inspect_format(content=binary)
    # 早期 BIFF 工作簿没有 OLE 容器签名，由 xlrd 进一步校验。
    return kind in ("xls", None)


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
