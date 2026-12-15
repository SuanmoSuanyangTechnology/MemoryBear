"""Activity summary formatting and fallback rules."""

import pytest
from app.services.summary_display import sanitize_summary_display


def test_plain_prose_is_kept_in_order_with_whitespace_collapsed():
    raw = "  用户短途出差通常坐高铁，\n\n  去杭州时偏好上午的车次。  \n"
    assert (
        sanitize_summary_display(raw)
        == "用户短途出差通常坐高铁，\n去杭州时偏好上午的车次。"
    )


def test_prose_paraphrasing_a_file_or_profile_is_still_valid():
    raw = "用户上传的差旅报销单显示其常坐高铁；画像是杭州常驻。"
    assert sanitize_summary_display(raw) == raw


def test_generic_angle_bracket_without_structure_is_plain_text():
    raw = "预算<b 30 元时改坐普通列车"
    assert sanitize_summary_display(raw) == raw


def test_markdown_heading_and_bullet_become_plain_lines():
    raw = "**高铁出行要求（上海-杭州）：**\n* **去程时间**：习惯乘坐上午九点左右的高铁。"
    assert sanitize_summary_display(raw) == (
        "高铁出行要求（上海-杭州）：\n去程时间：习惯乘坐上午九点左右的高铁。"
    )


def test_common_markdown_markers_are_dropped_without_losing_the_text():
    raw = (
        "## 出行偏好 ##\n"
        "> 用户常坐高铁，\n"
        "- 偏好**上午**车次\n"
        "+ 票价约 `120` 元\n"
        "1. 提前一天订票\n"
        "---\n"
        "![行程](https://example.com/a.png) 见[订单](https://example.com/b)\n"
    )
    expected = (
        "出行偏好\n"
        "用户常坐高铁，\n"
        "偏好上午车次\n"
        "票价约 120 元\n"
        "1. 提前一天订票\n"
        "行程 见订单"
    )
    assert sanitize_summary_display(raw) == expected


def test_blank_line_separated_paragraphs_stay_separate_lines():
    raw = "**第一段**\n\n**第二段**\n\n* 第三段"
    assert sanitize_summary_display(raw) == "第一段\n第二段\n第三段"


def test_literal_stars_and_underscores_that_are_not_emphasis_survive():
    raw = (
        "单价 3 * 4 = 12 元\n"
        "参数 user_id 与 max_retries 保持不变\n"
        "未闭合的 **星号 与 * 单星号都要保留"
    )
    assert sanitize_summary_display(raw) == raw


def test_identifiers_keep_their_underscores():
    raw = "调用 __init__ 时传入 user_id，公式是 2*3"
    assert sanitize_summary_display(raw) == raw


def test_code_spans_keep_their_literal_content():
    raw = "示例：`s = a * b` 与 **重点**"
    assert sanitize_summary_display(raw) == "示例：s = a * b 与 重点"


def test_comparisons_expressions_and_code_keep_literal_symbols():
    raw = "> 500 元时需审批\n2*3*4，约 ~5 到 ~8 元\n`[说明](url) **原文**`"
    assert sanitize_summary_display(raw) == raw.replace("`", "")


def test_markdown_inside_public_xml_keeps_only_allowed_text():
    raw = "<summary><content>* **靠窗**</content></summary><chunk>**原始对话**</chunk>"
    assert sanitize_summary_display(raw) == "靠窗"


def test_fenced_block_content_is_kept_verbatim():
    raw = "步骤：\n```\nvalue = a * b\n```\n完成"
    assert sanitize_summary_display(raw) == "步骤：\nvalue = a * b\n完成"


def test_unmatched_delimiters_are_preserved_without_blowing_up():
    raw = ("*a " * 2000).strip()
    assert sanitize_summary_display(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "\n\n",
        None,
    ],
)
def test_blank_summary_has_no_candidate(raw):
    assert sanitize_summary_display(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "No relevant information found.",
        "no relevant information found",
        "No relevant\ninformation found.",
        "  NO RELEVANT INFORMATION FOUND.  ",
        "信息不足",
        "信息不足。",
        "  未找到相关信息  ",
    ],
)
def test_no_information_markers_drop_the_candidate(raw):
    assert sanitize_summary_display(raw) is None


def test_no_information_marker_must_be_the_whole_answer():
    raw = "预算信息不足，但已确定目的地为杭州。"
    assert sanitize_summary_display(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "**No relevant information found.**",
        "* No relevant information found.",
        "- 信息不足",
        "## 信息不足。",
        "`未找到相关信息`",
    ],
)
def test_formatted_no_information_markers_still_drop_the_candidate(raw):
    assert sanitize_summary_display(raw) is None


def test_summary_block_contributes_only_its_content_field():
    raw = "<summary>\n<content>用户上次出差坐了高铁。</content>\n</summary>"
    assert sanitize_summary_display(raw) == "用户上次出差坐了高铁。"


def test_entity_block_contributes_only_its_name_field():
    raw = (
        "<entity>\n<name>高铁</name>\n"
        "<description>一种交通方式</description>\n"
        "<aliases-name>['动车']</aliases-name>\n</entity>"
    )
    assert sanitize_summary_display(raw) == "高铁"


def test_prose_and_allowed_blocks_keep_their_order():
    raw = (
        "用户常坐高铁。"
        "<summary><content>去杭州偏好上午车次。</content></summary>"
        "另外关注票价。"
        "<entity><name>杭州</name></entity>"
    )
    expected = "用户常坐高铁。\n去杭州偏好上午车次。\n另外关注票价。\n杭州"
    assert sanitize_summary_display(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "<user-info>\n<aliases-name>['小王']</aliases-name>\n</user-info>",
        (
            "<history-file-input>\n<file-name>差旅单.pdf</file-name>\n"
            "<summary>机密文件摘要</summary>\n</history-file-input>"
        ),
        "<input-file-summary>机密文件摘要</input-file-summary>",
        "<dialogue>\n<content>原始对话</content>\n</dialogue>",
        "<statement>原始语句</statement>",
        "<chunk>\n<content>原文片段</content>\n</chunk>",
        "<query>我出差通常坐什么车？</query>",
    ],
)
def test_excluded_blocks_alone_produce_no_candidate(raw):
    assert sanitize_summary_display(raw) is None


def test_excluded_blocks_are_skipped_whole_without_extracting_same_named_fields():
    raw = (
        "用户常坐高铁。"
        "<user-info>\n<summary>画像里的摘要不算正文</summary>\n"
        "<entity><name>内部实体</name></entity>\n</user-info>"
        "<history-file-input><summary>文件摘要</summary></history-file-input>"
        "<summary><content>去杭州偏好上午车次。</content></summary>"
    )
    assert sanitize_summary_display(raw) == "用户常坐高铁。\n去杭州偏好上午车次。"


def test_dtd_and_external_entities_are_refused():
    raw = (
        '<!DOCTYPE root [<!ENTITY secret "leak">]>'
        "<summary><content>&secret;</content></summary>"
    )
    assert sanitize_summary_display(raw) is None


def test_broken_structure_drops_the_candidate_instead_of_stripping_tags():
    raw = "<summary><content>用户常坐高铁。</summary>"
    assert sanitize_summary_display(raw) is None


def test_nested_markup_inside_an_allowed_field_drops_the_candidate():
    raw = "<summary><content>用户<b>常坐</b>高铁。</content></summary>"
    assert sanitize_summary_display(raw) is None


def test_long_summary_keeps_the_full_text():
    raw = "用户常坐高铁。" * 200
    cleaned = sanitize_summary_display(raw)
    assert cleaned is not None
    assert len(cleaned) > 1000
    assert cleaned == raw


@pytest.mark.parametrize(
    "raw",
    [
        {"summary": "内部值"},
        "<summary>内部值</summary>",
        "<entity>内部值</entity>",
        '<summary xmlns="private"><content>内部值</content></summary>',
        '<unknown attr="内部值"/>',
        "<unknown>内部值",
        '<unknown attr="内部值"',
        '{"summary": "内部值"}',
        '```json\n{"summary": "内部值"}\n```',
        '```\n{"summary": "内部值"}\n```',
        "You are a content compressor for Memory-Augmented Retrieval (RAG) systems.\nYour task is:",
        '```json\n内部值\n```',
        '**{"summary": "内部值"}**',
        "**You are a content compressor for Memory-Augmented Retrieval (RAG) systems.**",
    ],
)
def test_unusable_structure_is_never_displayed(raw):
    assert sanitize_summary_display(raw) is None


def test_unapproved_blocks_and_fields_do_not_hide_valid_prose():
    raw = '开头<unknown path="私密"/><summary>内部值</summary>结尾'
    assert sanitize_summary_display(raw) == "开头\n结尾"


@pytest.mark.parametrize("raw", ['前言\n{"summary": "内部值"}', "文字\x00内部值"])
def test_unusable_body_falls_back(raw):
    assert sanitize_summary_display(raw) is None
