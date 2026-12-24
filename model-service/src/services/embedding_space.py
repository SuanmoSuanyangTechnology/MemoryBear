"""分组向量空间。只信任服务端保存的部署资料和实际成功响应。"""

import json
from hashlib import sha256
from uuid import UUID

from redbear_model import ChannelSnapshot, ModelConfigSnapshot, ModelProvider
from redbear_model.bindings import client
from redbear_model.bindings.contracts import Query

from ..infrastructure.model_provider_config import get_default_provider_api_base


def has_prior_use(tenant_id: UUID, group_id: UUID) -> bool:
    """无法核实建库和重算证据时，禁止沿用旧向量。"""
    return bool(client.collect(Query(tenant_id=tenant_id, model_ids=[group_id], history=True)).prior)


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def evidence(model: ModelConfigSnapshot, channel: ChannelSnapshot) -> dict:
    """部署清单按调用名登记。版本、维度和预处理任一不明，不能授权替换。"""
    provider = model.provider
    base = channel.api_base or get_default_provider_api_base(provider, model.profile.type)
    profiles = channel.extra.get("embedding_models")
    profile = profiles.get(model.name) if isinstance(profiles, dict) else None
    profile = profile if isinstance(profile, dict) else {}
    revision, dims = profile.get("revision"), profile.get("dimensions")
    preprocess, normalization = profile.get("preprocessing"), profile.get("normalization")
    verified = (
        isinstance(revision, str)
        and revision.strip()
        and type(dims) is int
        and dims > 0
        and isinstance(preprocess, str)
        and preprocess.strip()
        and isinstance(normalization, str)
        and normalization.strip()
    )
    if channel.text_embeddings or provider in {ModelProvider.XINFERENCE, ModelProvider.SPEEDBEAR}:
        mode = "text"
    elif provider in {ModelProvider.OPENAI, ModelProvider.GPUSTACK}:
        mode = "tokens"
    else:
        mode = str(provider)
    deployment = [
        provider, model.name, (base or "").rstrip("/"), channel.source,
        channel.custom_protocol, None if verified else [revision, dims],
    ]
    if channel.source == "platform" and not verified:
        # 无版本证明时，即使渠道和模型名称未变，重建配置或更换目录也须重建索引。
        deployment.extend([str(model.model_config_id), model.platform_model_id])
    return {
        "member_ref": str(model.model_config_id)
        if model.custom_channel_id
        else f"{provider}/{model.name}",
        "channel_id": str(channel.id),
        "deployment": _digest(deployment),
        "revision": _digest(revision) if verified else None,
        "encoding": _digest([mode, preprocess, normalization, model.config]),
        "dimensions": dims if verified else None,
    }


def compatible(space: dict | None, candidate: dict) -> bool:
    if space is None:
        return True
    if not all(space.get(k) for k in ("channel_id", "member_ref", "deployment", "encoding")):
        return False
    if type(space.get("dimensions")) is not int or space["dimensions"] <= 0:
        return False
    if candidate["dimensions"] is not None and candidate["dimensions"] != space["dimensions"]:
        return False
    if space["encoding"] != candidate["encoding"] or space.get("revision") != candidate["revision"]:
        return False
    return all(
        space[k] == candidate[k] for k in ("channel_id", "member_ref", "deployment")
    ) or bool(candidate["revision"] and candidate["dimensions"])
