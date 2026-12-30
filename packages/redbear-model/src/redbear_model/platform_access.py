"""运营端与模型服务之间的批量平台授权协议，不携带租户凭据或额度。"""

from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from .bindings.client import internal_token

CHANNELS = "/internal/v1/platform/channels"
BATCH_SIZE = 50
SYSTEM = UUID(int=0)
HistoryId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
AccessStatus = Literal["created", "existing", "disabled", "revoked", "conflict"]
_RESULTS = TypeAdapter(dict[UUID, AccessStatus])


class AccessBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    tenants: dict[UUID, HistoryId | None] = Field(min_length=1, max_length=BATCH_SIZE)


def _post(base_url: str, action: str, tenant_id: UUID, payload: dict) -> object:
    token = internal_token()
    if not token:
        raise RuntimeError("缺少平台渠道补齐服务凭据")
    headers = {
        "X-Internal-Token": token,
        "X-Model-Actor-ID": str(SYSTEM),
        "X-Model-Tenant-ID": str(tenant_id),
        "X-Model-Source": "platform_admin",
    }
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as http:
        response = http.post(base_url.rstrip("/") + CHANNELS + action, headers=headers, json=payload)
        response.raise_for_status()
        envelope = response.json()
    if not isinstance(envelope, dict) or envelope.get("code") != 0:
        raise ValueError("平台渠道补齐响应异常")
    return envelope.get("data")


def abort_opening(base_url: str, tenant_id: UUID, opening_id: UUID) -> None:
    """只允许开户失败清理，不走删除租户全部渠道的通用入口。"""
    result = _post(base_url, "/abort-opening", tenant_id, {"opening_id": str(opening_id)})
    if (
        not isinstance(result, dict)
        or result.get("tenant_id") != str(tenant_id)
        or type(result.get("deleted")) is not int
        or result["deleted"] not in (0, 1)
    ):
        raise ValueError("开通清理回执不匹配")


def reconcile_access(base_url: str, tenants: dict[UUID, str | None]) -> dict[UUID, AccessStatus]:
    """仅接收完整批次的逐租户结果，超时或回执不全由原任务重试。"""
    body = AccessBatch(tenants=tenants)
    data = _post(base_url, "/reconcile", SYSTEM, body.model_dump(mode="json"))
    results = _RESULTS.validate_python(data)
    if results.keys() != tenants.keys():
        raise ValueError("平台渠道补齐回执不完整")
    return results
