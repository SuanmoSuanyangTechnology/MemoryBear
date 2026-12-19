import html
import uuid
from collections.abc import Iterator
from pathlib import Path

import chardet
import webencodings
from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from bs4.dammit import EncodingDetector

from ..token_utils import num_tokens_from_string, split_by_token_limit
from .base import DocumentParser

# 探测只用于没有有效 BOM、UTF-8 正文或编码声明的旧网页。
_DETECTION_BYTES = 64 * 1024
_MIN_DETECTION_CONFIDENCE = 0.6


def _legacy_encodings(data: bytes, offset: int) -> Iterator[str | None]:
    yield EncodingDetector.find_declared_encoding(data[:_DETECTION_BYTES], is_html=True)

    # 大段 ASCII 样式和脚本不能代表正文编码，从第一个 UTF-8 解码错误附近取样。
    start = offset if offset >= _DETECTION_BYTES else 0
    guess = chardet.detect(data[start : start + _DETECTION_BYTES])
    if guess["encoding"] and guess["confidence"] >= _MIN_DETECTION_CONFIDENCE:
        yield guess["encoding"]
    else:
        # 仅在缺少可靠探测结果时兼容无声明的中文旧网页。
        yield "gb18030"


def _decode_html(data: bytes) -> str:
    data, bom = EncodingDetector.strip_byte_order_mark(data)
    if bom:
        return data.decode(bom)

    # 短前缀即使探测置信度高也会误判。先严格验证全文，不能丢弃解码失败的字节。
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        offset = exc.start

    for label in _legacy_encodings(data, offset):
        encoding = webencodings.lookup(label) if label else None
        if encoding is None or encoding.name == "replacement":
            continue
        try:
            return encoding.codec_info.decode(data, "strict")[0]
        except UnicodeDecodeError:
            continue
    raise UnicodeError("无法使用网页声明或探测到的字符编码解码 HTML")


BLOCK_TAGS = [
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "div",
    "article",
    "section",
    "aside",
    "ul",
    "ol",
    "li",
    "table",
    "pre",
    "code",
    "blockquote",
    "figure",
    "figcaption",
]
TITLE_TAGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "#####", "h5": "#####", "h6": "######"}


class HtmlParser(DocumentParser):
    def parse(self, ctx):
        sections, tables = self.parse_blocks(ctx.filename, ctx.binary)
        table_results = [
            ((None, table.get("content", "")), "") for table in tables if table.get("content")
        ]
        return [(section, "") for section in sections if section], table_results

    def __call__(self, fnm, binary=None, chunk_token_num=512):
        txt = self.read_text(fnm, binary)
        return self.parser_txt(txt, chunk_token_num)

    def parse_blocks(self, fnm, binary=None):
        txt = self.read_text(fnm, binary)
        return self.parser_blocks(txt)

    @staticmethod
    def read_text(fnm: str | Path, binary: bytes | None = None) -> str:
        return _decode_html(Path(fnm).read_bytes() if binary is None else binary)

    @classmethod
    def parser_txt(cls, txt, chunk_token_num):
        if not isinstance(txt, str):
            raise TypeError("txt type should be string!")

        block_txt_list, table_list = cls.parser_blocks(txt)
        sections = cls.chunk_block(block_txt_list, chunk_token_num=chunk_token_num)
        for table in table_list:
            sections.append(table.get("content", ""))
        return sections

    @classmethod
    def parser_blocks(cls, txt):
        if not isinstance(txt, str):
            raise TypeError("txt type should be string!")

        temp_sections = []
        soup = BeautifulSoup(txt, "html5lib")
        # delete <style> tag
        for style_tag in soup.find_all(["style", "script"]):
            style_tag.decompose()
        # delete <script> tag in <div>
        for div_tag in soup.find_all("div"):
            for script_tag in div_tag.find_all("script"):
                script_tag.decompose()
        # delete inline style
        for tag in soup.find_all(True):
            if "style" in tag.attrs:
                del tag.attrs["style"]
        # delete HTML comment
        for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
            comment.extract()

        cls.read_text_recursively(soup.body, temp_sections)
        return cls.merge_block_text(temp_sections)

    @classmethod
    def split_table(cls, html_table, chunk_token_num=512):
        soup = BeautifulSoup(html_table, "html.parser")
        rows = soup.find_all("tr")
        tables = []
        current_table = []
        current_count = 0
        table_str_list = []
        for row in rows:
            token_count = num_tokens_from_string(str(row))
            if current_count + token_count > chunk_token_num:
                if current_table:
                    tables.append(current_table)
                current_table = []
                current_count = 0
            current_table.append(row)
            current_count += token_count
        if current_table:
            tables.append(current_table)

        for table_rows in tables:
            new_table = soup.new_tag("table")
            for row in table_rows:
                new_table.append(row)
            table_str_list.append(str(new_table))

        return table_str_list

    @classmethod
    def read_text_recursively(
        cls, element, parser_result, chunk_token_num=512, parent_name=None, block_id=None
    ):
        if isinstance(element, NavigableString):
            content = element.strip()

            def is_valid_html(content):
                try:
                    soup = BeautifulSoup(content, "html.parser")
                    return bool(soup.find())
                except Exception:
                    return False

            return_info = []
            if content:
                if is_valid_html(content):
                    soup = BeautifulSoup(content, "html.parser")
                    child_info = cls.read_text_recursively(
                        soup, parser_result, chunk_token_num, element.name, block_id
                    )
                    parser_result.extend(child_info)
                else:
                    info = {
                        "content": element.strip(),
                        "tag_name": "inner_text",
                        "metadata": {"block_id": block_id},
                    }
                    if parent_name:
                        info["tag_name"] = parent_name
                    return_info.append(info)
            return return_info
        elif isinstance(element, Tag):
            if str.lower(element.name) == "table":
                table_info_list = []
                table_id = str(uuid.uuid1())
                table_list = [html.unescape(str(element))]
                for t in table_list:
                    table_info_list.append(
                        {
                            "content": t,
                            "tag_name": "table",
                            "metadata": {"table_id": table_id, "index": table_list.index(t)},
                        }
                    )
                return table_info_list
            else:
                block_id = None
                if str.lower(element.name) in BLOCK_TAGS:
                    block_id = str(uuid.uuid1())
                for child in element.children:
                    child_info = cls.read_text_recursively(
                        child, parser_result, chunk_token_num, element.name, block_id
                    )
                    parser_result.extend(child_info)
        return []

    @classmethod
    def merge_block_text(cls, parser_result):
        block_content = []
        current_content = ""
        table_info_list = []
        lask_block_id = None
        for item in parser_result:
            content = item.get("content")
            tag_name = item.get("tag_name")
            title_flag = tag_name in TITLE_TAGS
            block_id = item.get("metadata", {}).get("block_id")
            if block_id:
                if title_flag:
                    content = f"{TITLE_TAGS[tag_name]} {content}"
                if lask_block_id != block_id:
                    if lask_block_id is not None:
                        block_content.append(current_content)
                    current_content = content
                    lask_block_id = block_id
                else:
                    current_content += (" " if current_content else "") + content
            else:
                if tag_name == "table":
                    table_info_list.append(item)
                else:
                    current_content += (" " if current_content else "") + content
        if current_content:
            block_content.append(current_content)
        return block_content, table_info_list

    @classmethod
    def chunk_block(cls, block_txt_list, chunk_token_num=512):
        chunks = []
        current_block = ""
        current_token_count = 0

        for block in block_txt_list:
            block_token_count = num_tokens_from_string(block)
            if block_token_count > chunk_token_num:
                if current_block:
                    chunks.append(current_block)
                chunks.extend(split_by_token_limit(block, chunk_token_num))
                current_block = ""
                current_token_count = 0
            else:
                if current_token_count + block_token_count <= chunk_token_num:
                    current_block += ("\n" if current_block else "") + block
                    current_token_count += block_token_count
                else:
                    chunks.append(current_block)
                    current_block = block
                    current_token_count = block_token_count

        if current_block:
            chunks.append(current_block)

        return chunks
