"""仅生成 progress_msg。诊断、回执和任务状态不使用这里的展示文案。"""

from __future__ import annotations

from error_core.codes import BizCode, coerce_code
from error_core.messages import user_message

from .progress import add_progress, without_progress

# 重试与最终结果互斥。调用者必须依据实际的重试安排传入 retry。
RETRY_SUFFIX = "系统将自动重试，无需重复操作"


def failure(stage: str, advice: str | None = None, *, retry: bool = False) -> str:
    """有操作建议时明确下一步，内部异常只说明业务影响。"""
    if retry:
        return f"{stage}暂未完成，{RETRY_SUFFIX}"
    if advice:
        return f"{stage}失败：{advice}"
    if stage in {"Wiki 生成", "知识图谱更新", "问答入库", "问答向量化"}:
        return f"{stage}失败。如需帮助，请联系管理员"
    return f"{stage}失败，请稍后重试。如问题持续，请联系管理员"


def update_retry(current: str | None, stage: str, *, retry: bool) -> str:
    message = failure(stage, retry=True)
    if retry:
        if (current or "").split("\n", 1)[0].endswith(message):
            return current or ""
        return add_progress(without_progress(current, message), message)
    return without_progress(current, message)


KEY_QUOTA = "当前 API Key 额度已用完，请联系管理员恢复额度"
QUOTA = "模型调用额度不足，请联系管理员恢复额度"
CREDENTIAL = "模型授权不可用，请联系管理员检查密钥和权限"
MODEL_CONFIG = "模型配置不可用，请检查知识库的模型设置或联系管理员"
LIMITED = "模型请求过于频繁，请稍后重试"

# 兼容既有分块回执中的中英文用户提示；不拼接未经识别的上游文本。
_ADVICE = {
    "当前 API Key 额度已用完，请更换密钥或联系管理员": KEY_QUOTA,
    "This API key has run out of quota, please use another key or contact the administrator":
        KEY_QUOTA,
    "租户余额不足，请充值后再试": "租户余额不足，请联系管理员充值",
    "Tenant balance is insufficient, please top up and retry": "租户余额不足，请联系管理员充值",
    "项目可用额度不足，请调整项目预算后再试": "项目可用额度不足，请联系管理员调整项目预算",
    "Project budget is insufficient, please raise the project budget and retry":
        "项目可用额度不足，请联系管理员调整项目预算",
    "模型调用额度不足，请充值后再试": QUOTA,
    "Model quota is insufficient, please top up and retry": QUOTA,
    "模型调用额度不足，请检查可用额度": QUOTA,
    "模型服务身份验证失败，请检查模型凭据": CREDENTIAL,
    "模型服务拒绝访问，请检查模型权限": CREDENTIAL,
    "模型服务调用配置无效": MODEL_CONFIG,
    "模型调用过于频繁，请稍后重试": LIMITED,
}

_BY_CODE = {
    BizCode.QUOTA_EXCEEDED: QUOTA,
    BizCode.API_KEY_QUOTA_EXCEEDED: KEY_QUOTA,
    BizCode.API_KEY_DAILY_LIMIT_EXCEEDED: "今日模型调用额度已用完，请明天再试或联系管理员",
    BizCode.API_KEY_INVALID: "模型的 API Key 无效，请联系管理员检查密钥",
    BizCode.API_KEY_MISSING: CREDENTIAL,
    BizCode.API_KEY_NOT_FOUND: CREDENTIAL,
    BizCode.API_KEY_INVALID_SCOPE: CREDENTIAL,
    BizCode.API_KEY_INVALID_RESOURCE: CREDENTIAL,
    BizCode.CREDENTIAL_DECRYPT_ERROR: CREDENTIAL,
    BizCode.API_KEY_QPS_LIMIT_EXCEEDED: LIMITED,
    BizCode.API_KEY_RATE_LIMIT_EXCEEDED: LIMITED,
    BizCode.API_KEY_INACTIVE: CREDENTIAL,
    BizCode.API_KEY_EXPIRED: CREDENTIAL,
    BizCode.MODEL_NOT_FOUND: MODEL_CONFIG,
    BizCode.MODEL_CONFIG_INVALID: MODEL_CONFIG,
    BizCode.MODEL_DEPRECATED: "模型已下线，请选择其他可用模型或联系管理员",
    BizCode.MODEL_NOT_CONFIGURED: "请先在知识库设置中选择所需模型",
    BizCode.CHANNEL_DISABLED: MODEL_CONFIG,
    BizCode.SPEEDBEAR_CHANNEL_MISSING: MODEL_CONFIG,
    BizCode.RATE_LIMITED: LIMITED,
    BizCode.RATE_LIMIT_EXCEEDED: LIMITED,
}
for _code, _advice in _BY_CODE.items():
    for _locale in ("zh", "en"):
        if _label := user_message(_code, _locale):
            _ADVICE[_label.rstrip("。")] = _advice


def model_advice(
    reason: str | None = None, *, code: str | int | None = None, status: int | None = None,
) -> str | None:
    if isinstance(reason, str):
        match = _ADVICE.get(reason.strip().rstrip("。"))
        if match:
            return match
        if reason.endswith("模型配置或授权不可用，请重新选择模型并检查授权。"):
            return MODEL_CONFIG
        if "模型不支持本次操作，请选择支持此操作的" in reason:
            return "当前模型不支持此操作，请在知识库设置中更换模型"
    if isinstance(code, int) or (isinstance(code, str) and code.isascii() and len(code) < 80):
        if advice := _BY_CODE.get(coerce_code(code)):
            return advice
    if not isinstance(status, int):
        return None
    return {401: CREDENTIAL, 403: CREDENTIAL, 402: QUOTA, 429: LIMITED}.get(status)
