"""Wiki 失败进度的用户文案；原始异常与模型输出仅保留在诊断日志。"""

from ...utils.progress_errors import CREDENTIAL, MODEL_CONFIG, failure, model_advice
from .config import WikiError

_ACTIONS = {
    "KB_RETRIEVAL_MODEL_NOT_FOUND": MODEL_CONFIG,
    "KB_RETRIEVAL_MODEL_INACTIVE": MODEL_CONFIG,
    "KB_RETRIEVAL_MODEL_CREDENTIAL_INVALID": CREDENTIAL,
    "KB_RETRIEVAL_MODEL_CREDENTIAL_UNAVAILABLE": CREDENTIAL,
    "KB_RETRIEVAL_MODEL_CHANNEL_UNAVAILABLE": "模型通道不可用，请联系管理员检查模型配置",
    "KB_RETRIEVAL_MODEL_CHANNEL_EXHAUSTED": "模型服务暂时不可用，请稍后重试",
    "WIKI_MODEL_OUTPUT_TRUNCATED": "模型输出达到长度上限，未能生成完整内容",
    "WIKI_PAGE_TIME_EXHAUSTED": "页面处理超时，请稍后重试",
    "WIKI_PAGE_BUDGET_EXHAUSTED": "关联资料整理次数已达上限，请联系管理员检查页面处理设置",
    "WIKI_COMPACTION_BUDGET_EXCEEDED": "关联资料过多，未能在处理上限内完成整理",
    "WIKI_MODEL_REQUIRED": "请在知识库设置中选择用于生成 Wiki 的语言模型",
    "WIKI_CONTEXT_BUDGET_EXCEEDED": "内容超出模型输入长度，请缩短文档或更换支持更长输入的模型",
    "WIKI_SOURCE_BUDGET_EXCEEDED": "文档内容过长，请拆分后上传",
    "WIKI_TOPIC_BUDGET_EXCEEDED": "文档主题过多，请按主题拆分后上传",
    "WIKI_EVIDENCE_ITEM_TOO_LARGE": "引用内容过长，请缩短分块后重试",
    "WIKI_SOURCE_INCOMPLETE": "文档内容不完整，请检查文档处理结果",
    "WIKI_SOURCE_FAILED": "请先解决文档处理失败的问题",
    "WIKI_SOURCE_ALREADY_FAILED": "请先解决文档处理失败的问题",
    "WIKI_SOURCE_UNAVAILABLE": "请检查引用的原文是否仍然可用",
    "WIKI_IDENTITY_AMBIGUOUS": "存在多个同名主题，请检查并整理重复的 Wiki 页面",
    "WIKI_DOCUMENT_UNAVAILABLE": "请检查原文档是否已被删除或停用",
}

_MODEL_ADVICE = {
    "timeout": "模型响应超时，请稍后重试",
    "unavailable": "模型服务暂时不可用，请稍后重试",
    "configuration": MODEL_CONFIG,
    "output_limit": "输出长度超过模型上限，请更换模型或联系管理员调整配置",
    "parameters": "模型拒绝了本次请求，请联系管理员检查调用参数",
}

_STAGES = {
    "model_init": "Wiki 模型准备",
    "model_resolve": "Wiki 模型准备",
    "wiki_candidates_v1": "Wiki 内容提取",
    "wiki_evidence_compact_v1": "Wiki 资料整理",
    "wiki_taxonomy_v2": "Wiki 目录分类",
    "wiki_summary_markdown_v1": "Wiki 摘要生成",
    "wiki_identity_v2": "Wiki 主题匹配",
    "wiki_chunk_citations_v2": "Wiki 来源引用提取",
    "wiki_page_original_v2": "Wiki 页面生成",
    "map_pending": "Wiki 内容提取",
    "reducing": "Wiki 页面生成",
}


def failure_message(error: WikiError, *, retry: bool, stage: str = "", page_id=None) -> str:
    detail = error.diagnostics
    if retry:
        return failure("Wiki 生成", retry=True)
    label = _STAGES.get(detail.get("stage"), _STAGES.get(stage, "Wiki 处理"))
    advice = _failure_reason(error)
    if not advice:
        return failure("Wiki 生成")
    return f"{label}未完成，{advice}"


def _failure_reason(error: WikiError) -> str | None:
    detail = error.diagnostics
    if error.code == "KB_MODEL_UNAVAILABLE":
        if advice := _MODEL_ADVICE.get(detail.get("model_failure")):
            return advice
        for cause in [detail, *detail.get("causes", [])]:
            advice = model_advice(
                code=cause.get("remote_code"),
                status=cause.get("http_status") or cause.get("status_code"),
            )
            if advice:
                return advice
    if error.code == "WIKI_MODEL_OUTPUT_INVALID":
        message = detail.get("error_message", "")
        if message.endswith("has no valid type evidence"):
            return "模型提供的主题分类依据未通过原文校验"
        if message.startswith("Compaction returned "):
            return "模型未返回有效的来源依据"
        if "Invalid navigation category" in message:
            return "模型生成的目录名称不符合分类规则"
        if message.startswith("Unknown or missing evidence handles:"):
            return "模型生成的来源引用或页面链接无效，或缺少必需引用"
        if message in {"Evidence was omitted during compaction",
                       "Wiki page has no valid evidence handles after filtering"}:
            return "模型生成的内容缺少有效来源依据"
        if "page link" in message.lower() or "页面链接" in message:
            return "模型生成的页面链接目标不在允许的主题范围内"
        if detail.get("validation_errors") or detail.get("json_error"):
            return "模型返回的数据格式或字段不符合要求"
        if ("must not be blank" in message or "模型摘要正文为空" in message
                or "must not consist only of line breaks" in message):
            return "模型没有生成有效的 Wiki 正文或摘要"
        if message == "Executable Markdown links are not allowed":
            return "模型生成的 Markdown 包含可执行链接"
        return "模型生成的内容未通过校验，请稍后重试"
    return _ACTIONS.get(error.code)
