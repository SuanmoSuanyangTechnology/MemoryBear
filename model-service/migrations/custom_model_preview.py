"""租户自备模型迁移的只读预览。"""

import hashlib
import json
import os
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.exceptions import InvalidTag
from pydantic import TypeAdapter
from redbear_model import (
    ChannelSnapshot,
    CredentialCipher,
    ModelProvider,
    credential_sha256,
    legacy_capability_columns,
)
from redbear_model.bindings.client import collect
from redbear_model.bindings.contracts import Query
from redbear_model.resolver import order_channel_candidates
from sqlalchemy import Connection, RowMapping, text

PROVIDERS = {p.value for p in ModelProvider}
CHAT = {"openai", "minimax", "dashscope", "volcano", "xinference", "gpustack"}
EMBEDDING = {"openai", "xinference", "gpustack"}


def read_references(
    tenant: UUID,
) -> tuple[dict[UUID, list[str]], dict[str, list], list[str], list[dict]]:
    data = collect(Query(tenant_id=tenant, preview=True))
    # 不依赖各服务的返回顺序。仅采集直接声明，分组、公开别名在模型服务内展开。
    requirements = sorted(
        (b.model_dump(mode="json", exclude={"label"}) for b in data.bindings),
        key=lambda item: (item["source"], item["object_id"], item["slot"], item["model_id"]),
    )
    locations = defaultdict(list, {mid: sorted(paths) for mid, paths in data.locations.items()})
    return locations, data.indexes, sorted(data.invalid), requirements


_CONFIGS = text("""
    SELECT m.id, m.name, m.provider, m.type, m.is_active, m.model_id, m.is_composite, m.is_public,
           m.config, m.updated_at, m.features, m.capability, m.input_modalities,
           m.output_modalities, m.is_omni, to_jsonb(m)->>'display_name' AS display_name,
           to_jsonb(m) AS original, b.provider AS base_provider, b.name AS base_name,
           b.type AS base_type, b.is_deprecated
    FROM model_configs m LEFT JOIN model_bases b ON b.id = m.model_id
    WHERE ((m.tenant_id = :tenant AND (NOT m.is_public OR m.provider = 'composite'))
        OR (m.is_public AND m.provider <> 'speedbear' AND m.id = ANY(:refs)))
      AND m.channel_id IS NULL
      AND m.custom_removed_at IS NULL
      AND NOT (m.provider = 'speedbear' AND (
          m.model_id IS NOT NULL OR m.config->>'upstream_model_id' IS NOT NULL
      ))
    ORDER BY m.id
""")

_CHANNELS = text("""
    SELECT id, provider, tenant_id, model_names, api_base, credential_encrypted,
           credential_sha256, priority, is_active, created_at, updated_at, to_jsonb(c) AS original,
           EXISTS (
               SELECT 1 FROM model_configs m
               WHERE m.tenant_id = c.tenant_id AND m.channel_id = c.id
           ) AS has_assignment
    FROM model_channels c WHERE tenant_id = :tenant AND source = 'manual' ORDER BY id
""")

_UNKNOWN = text("""
    SELECT id FROM model_channels WHERE tenant_id = :tenant
      AND (source IS NULL OR source NOT IN ('manual', 'platform', 'custom')) ORDER BY id
""")


def _valid_inputs(proof: dict) -> bool:
    original = proof.get("original_input")
    target = proof.get("target_input")
    return (
        isinstance(original, dict)
        and isinstance(target, dict)
        and type(original.get("batch_size")) is int
        and original["batch_size"] > 0
        and isinstance(original.get("pretokenized"), bool)
        and all(
            isinstance(original.get(k), str) and original[k].strip()
            for k in ("encoding", "preprocessing")
        )
        and _version(original) == _version(target)
    )


def _compatible_space(built: dict, mid: str, proof: dict) -> bool:
    space = proof.get("space")
    if (
        not isinstance(space, dict)
        or not mid
        or not built.get("member_ref")
        or not built.get("channel_id")
    ):
        return False
    if type(space.get("dimensions")) is not int:
        return False
    if type(built.get("dimensions")) is not int or built["dimensions"] <= 0:
        return False
    if not all(
        isinstance(built.get(k), str) and built[k].strip()
        for k in ("encoding", "preprocessing", "deployment")
    ):
        return False
    inputs = proof.get("target_input", space)
    for key in ("encoding", "preprocessing"):
        if not isinstance(inputs, dict) or built[key] != inputs.get(key):
            return False
    if any(
        built.get(k) != space.get(k)
        for k in ("revision", "dimensions", "encoding", "preprocessing")
    ):
        return False
    if (
        built["member_ref"] == mid
        and built["channel_id"] == proof.get("channel_id")
        and built["deployment"] == space.get("deployment")
    ):
        return True
    # 同维度、同名或同组不证明可共用索引，替换成员另需版本和等价依据。
    return bool(
        built.get("revision")
        and space.get("deployment")
        and _recorded(built.get("equivalence", {}))
    )


def _capabilities(model: RowMapping) -> tuple:
    if model.input_modalities:
        return tuple(model.input_modalities), tuple(model.output_modalities), tuple(model.features)
    if _family(model.type) in {"llm", "embedding"}:
        return legacy_capability_columns(
            type=model.type,
            provider=model.provider,
            capabilities=model.capability,
            is_omni=model.is_omni,
        )
    return (), tuple(model.capability), model.is_omni


def _review(model: RowMapping, *, verified_speedbear: bool) -> str:
    params = model.config if model.config is not None else {}
    if model.provider == "speedbear" and not verified_speedbear:
        return "check_source"
    if (
        not isinstance(params, dict)
        or params.get("use_responses_api")
        or (params.get("output_version") == "responses/v1")
    ):
        return "check_adapter"
    if model.type in (None, ""):
        return "check_declaration"
    if (model.provider in CHAT or verified_speedbear) and _family(model.type) == "llm":
        return "chat_candidate"
    if (
        (model.provider in EMBEDDING or verified_speedbear)
        and model.type == "embedding"
        and not (set(_capabilities(model)[0]) - {"text"})
        and not model.is_omni
    ):
        return "embedding_candidate"
    return "check_adapter"


def _check_key(row: RowMapping, cipher: CredentialCipher, blockers: list[str]) -> str:
    try:
        key = cipher.decrypt(row.credential_encrypted, aad=f"{row.provider}:{row.tenant_id}")
    except (ValueError, InvalidTag):
        blockers.append("decrypt_failed")
        return "****"
    if not key.strip() or credential_sha256(key) != row.credential_sha256:
        blockers.append("invalid_credential")
    return "****" + key[-4:] if len(key) >= 12 else "****"


def _version(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _recorded(proof: dict) -> bool:
    return (
        isinstance(proof, dict)
        and isinstance(proof.get("record_id"), str)
        and bool(proof["record_id"].strip())
    )


def _records(data: dict, section: str) -> dict[str, dict]:
    items = data.get(section, {})
    if not isinstance(items, dict) or not all(isinstance(item, dict) for item in items.values()):
        raise ValueError("核验资料格式有误")
    return items


def _address(row: RowMapping, proof: dict, blockers: list[str]) -> str | None:
    address = proof.get("address")
    if isinstance(address, str) and _recorded(proof):
        url = urlsplit(address)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and not url.username
            and not url.password
            and not url.fragment
            and not url.query
            and (not row.api_base or row.api_base == address)
        ):
            return address
    blockers.append("address_unverified")
    return row.api_base


def _members(model: RowMapping) -> list:
    members = model.config.get("members") if isinstance(model.config, dict) else None
    return members if isinstance(members, list) else []


def _family(kind: str) -> str:
    return "llm" if kind and kind.lower() == "chat" else kind


def _usage(db: Connection, tenant_id: UUID) -> Sequence[RowMapping]:
    window = timedelta(minutes=int(os.getenv("MODEL_USAGE_LOAD_WINDOW_MINUTES", "15")))
    params = {"tenant": tenant_id, "window": window, "recent": max(window, timedelta(days=30))}
    return (
        db.execute(
            text("""
        SELECT config_id, provider, model_name, channel_id,
               max(created_at) >= timezone('utc', now()) - interval '30 days' AS recent_hit,
               count(*) FILTER (WHERE created_at >= timezone('utc', now()) - :window) AS load
        FROM model_usage_records
        WHERE tenant_id = :tenant AND channel_id IS NOT NULL
          AND created_at >= timezone('utc', now()) - :recent
        GROUP BY config_id, provider, model_name, channel_id
    """),
            params,
        )
        .mappings()
        .all()
    )


def _platform(
    db: Connection, params: dict, groups: list[RowMapping], channels: Sequence[RowMapping]
) -> tuple[dict, dict]:
    speedbear = {
        item["model_name"]
        for g in groups
        for item in _members(g)
        if isinstance(item, dict)
        and item.get("provider") == "speedbear"
        and isinstance(item.get("model_name"), str)
    }
    platform = {}
    if speedbear:
        for match in db.execute(
            text("""
            SELECT name, array_agg(id ORDER BY id) AS ids FROM model_configs
            WHERE provider = 'speedbear' AND name = ANY(:names) AND is_active
              AND channel_id IS NULL AND custom_removed_at IS NULL
              AND (is_public OR (tenant_id = :tenant AND model_id IS NOT NULL))
            GROUP BY name
        """),
            {"tenant": params["tenant"], "names": sorted(speedbear)},
        ):
            platform[match.name] = [str(mid) for mid in match.ids]
    managed = {}
    if speedbear or any(c.provider == "speedbear" for c in channels):
        managed = {
            str(c.id): c.model_names
            for c in db.execute(
                text("""
            SELECT id, model_names FROM model_channels WHERE tenant_id = :tenant
              AND provider = 'speedbear' AND source = 'platform' AND is_active
        """),
                params,
            )
        }

    return platform, managed


def _names(raw: object) -> set[str | None]:
    # 只有真正的空数组表示供应商通用。无效清单不参与匹配。
    if not isinstance(raw, list) or any(not isinstance(n, str) or not n.strip() for n in raw):
        return set()
    return set(raw) or {None}


def _routes(
    channels: Sequence[RowMapping], names: dict, connections: dict, loads: Counter[UUID]
) -> tuple[dict, dict]:
    candidates = []
    rank = {}
    for row in channels:
        if not row.is_active or not names[row.id]:
            continue
        cid = str(row.id)
        rank[cid] = (
            -row.priority,
            -connections[cid]["coverage"],
            row.created_at is None,
            row.created_at,
            row.id,
        )
        created = row.created_at.replace(tzinfo=UTC) if row.created_at is not None else None
        candidates.append(
            ChannelSnapshot(
                id=row.id,
                tenant_id=row.tenant_id,
                provider=row.provider,
                priority=row.priority,
                model_names=tuple(row.model_names),
                created_at_ms=int(created.timestamp() * 1000) if created else 0,
                updated_at_ms=0,
                credential_encrypted="",
                credential_sha256="",
                credential_masked="****",
            )
        )

    # 清单已排除空名称。以空锚点复用旧排序的同类规则，各桶只排一次。
    pool: dict[tuple[str, str | None], list[str]] = defaultdict(list)
    for channel in order_channel_candidates(candidates, model_name="", loads=loads):
        for name in names[channel.id]:
            pool[channel.provider, name].append(str(channel.id))
    return pool, {key: min(ids, key=rank.__getitem__) for key, ids in pool.items()}


def _resolve_group(
    group: RowMapping, by_name: dict, platform: dict, references: dict, hits: dict
) -> dict:
    members = _members(group)
    resolved: list[str | None] = []
    issues = [] if members else ["invalid_members"]
    for pos, member in enumerate(members):
        resolved.append(None)
        if not isinstance(member, dict) or not all(
            isinstance(member.get(field), str) and member[field].strip()
            for field in ("provider", "model_name")
        ):
            issues.append("invalid_member")
            continue
        provider, name = member["provider"], member["model_name"]
        matches = by_name[provider, name]
        if provider == "speedbear" and name in platform:
            if matches or len(platform[name]) != 1 or member.get("model_config_id") is not None:
                issues.append("ambiguous_member")
            else:
                resolved[pos] = "platform"
            continue
        if len(matches) != 1:
            issues.append("ambiguous_member" if matches else "missing_member")
            continue
        local = matches[0]
        if member.get("model_config_id", str(local.id)) != str(local.id):
            issues.append("member_id_mismatch")
            continue
        if not local.is_active or _family(local.type) != _family(group.type):
            issues.append("member_availability_changed")
        resolved[pos] = str(local.id)
        references[local.id].append(f"group:{group.id}:{pos}")
        hits[local.id, provider, name].update(hits[group.id, provider, name])
    return {"members": resolved, "blockers": issues, "references": references[group.id]}


def _check_target(proof: dict, review: str, target: str) -> list[str]:
    if proof.get("channel_id") != target or not _recorded(proof):
        return ["target_unverified"]
    checks = ["service", "account", "model_access", "parameters", "capabilities"]
    issues = []
    if review == "chat_candidate":
        checks.extend(["non_stream", "stream", "tools", "multimodal"])
        if proof.get("path") != "chat/completions":
            issues.append("native_or_unknown")
    elif review == "embedding_candidate":
        if not _valid_inputs(proof):
            issues.append("vector_input_unverified")
        if proof.get("path") != "embeddings":
            issues.append("native_or_unknown")
    elif review == "check_declaration":
        checks.append("maintenance_only")
    issues.extend(f"{key}_unverified" for key in checks if proof.get(key) is not True)
    return issues


def _indexes_verified(
    entry: RowMapping,
    item: dict,
    mids: list[str],
    audit: dict,
    indexes: dict,
    model_proofs: dict,
    platform: dict,
    managed: dict,
) -> bool:
    builds = audit.get("builds")
    required = set(item["references"]) & indexes.keys()
    stored = (entry.config or {}).get("embedding_space") if "members" in item else None
    if not _recorded(audit) or not isinstance(builds, dict) or not required.issubset(builds):
        return False
    if stored is not None and (not isinstance(stored, dict) or not any(builds.values())):
        return False
    targets = {mid: model_proofs.get(mid, {}) for mid in mids}
    platform_proofs = _records(audit, "platform_members")
    for pos, value in enumerate(item.get("members", [])):
        if value == "platform":
            candidate_proof = platform_proofs.get(str(pos), {})
            member_id = candidate_proof.get("member_ref")
            name = _members(entry)[pos]["model_name"]
            if (
                not _recorded(candidate_proof)
                or platform[name] != [member_id]
                or str(candidate_proof.get("channel_id")) not in managed
            ):
                candidate_proof = {}
            targets[platform[name][0]] = candidate_proof
    for location, built in builds.items():
        if built is None and location in required:
            if location.startswith("workspace:") or (
                location.startswith("knowledge:") and indexes[location][1] == 0
            ):
                continue
        if (
            not isinstance(built, dict)
            or (stored and any(stored.get(k) != built.get(k) for k in stored))
            or not all(_compatible_space(built, mid, p) for mid, p in targets.items())
        ):
            return False

    return True


def preview_transaction(
    db: Connection,
    tenant_id: UUID,
    cipher: CredentialCipher,
    evidence: dict | None,
) -> dict[str, Any]:
    """在切换事务已锁定的连接上重做同一份盘点。"""
    references, indexes, invalid, requirements = read_references(tenant_id)
    params = {"tenant": tenant_id, "refs": list(references)}
    configs = db.execute(_CONFIGS, params).mappings().all()
    channels = db.execute(_CHANNELS, params).mappings().all()
    unknown = [str(cid) for cid in db.scalars(_UNKNOWN, params)]
    groups = [m for m in configs if m.provider == "composite"]
    platform, managed = _platform(db, params, groups, channels)
    usage = _usage(db, tenant_id)
    loads: Counter[UUID] = Counter()
    hits: dict[tuple[UUID, str, str], set[UUID]] = defaultdict(set)
    for event in usage:
        loads[event.channel_id] += event.load
        if event.recent_hit:
            hits[event.config_id, event.provider, event.model_name].add(event.channel_id)
    if not TypeAdapter(bool).validate_python(os.getenv("MODEL_USAGE_LEAST_USED_ENABLED", "true")):
        loads.clear()

    for locations in references.values():
        locations.sort()
    # 只将本次盘点相关的引用和近期命中纳入快照，避免平台调用使自备凭据的核验失效。
    scope = {c.id for c in configs}
    bindings = {str(mid): locations for mid, locations in references.items() if mid in scope}
    index_versions = {
        loc: indexes[loc] for locations in bindings.values() for loc in locations if loc in indexes
    }
    recent_hits = sorted(
        (mid, provider, name, sorted(ids))
        for (mid, provider, name), ids in hits.items()
        if mid in scope
    )
    snapshot = _version(
        [
            tenant_id,
            bindings,
            requirements,
            invalid,
            index_versions,
            platform,
            managed,
            unknown,
            [dict(c) for c in configs],
            [dict(c) for c in channels],
            recent_hits,
        ]
    )
    tenant_blockers = ["unknown_source"] if unknown else []
    # 已挂在手动渠道上的配置不参加自动分配，防止重建清单时丢失原绑定。
    if any(c.has_assignment for c in channels):
        tenant_blockers.append("existing_manual_binding")
    if invalid:
        tenant_blockers.append("invalid_reference")
    if evidence is not None and evidence.get("snapshot_version") != snapshot:
        tenant_blockers.append("stale_evidence")
        evidence = None
    evidence = evidence or {}
    model_proofs = _records(evidence, "models")
    channel_proofs = _records(evidence, "channels")
    index_proofs = _records(evidence, "indexes")
    addresses = {}
    fingerprints = {}
    mismatches = [str(m.id) for m in configs if (m.provider == "composite") != m.is_composite]
    shared = [m for m in configs if m.is_public and m.provider != "composite"]
    configs = [m for m in configs if not m.is_public and m.provider != "composite"]
    names = {c.id: _names(c.model_names) for c in channels}
    coverage_keys = {(c.provider, n) for c in channels for n in names[c.id]}
    catalog_review = {
        str(m.id): references[m.id]
        for m in configs
        if m.model_id is not None
        and (m.provider, None) not in coverage_keys
        and (m.provider, m.name) not in coverage_keys
    }
    if catalog_review:
        tenant_blockers.append("catalog_source_unverified")
        configs = [m for m in configs if str(m.id) not in catalog_review]
    enabled: dict[str, set[str]] = defaultdict(set)
    for config in configs:
        if config.is_active:
            enabled[config.provider].add(config.name)
    connections: dict[str, Any] = {}
    source_review = set(unknown)
    for row in channels:
        problems: list[str] = []
        cid = str(row.id)
        proof = channel_proofs.get(cid, {})
        if (
            proof.get("source") != "tenant"
            or not _recorded(proof)
            or (row.provider == "speedbear" and proof.get("platform_usage_excluded") is not True)
        ):
            if row.provider == "speedbear":
                source_review.add(cid)
            problems.append("unknown_source")
        if row.provider not in CHAT and row.provider != "speedbear":
            problems.append("native_or_unknown")
        if proof.get("protocol") != "openai":
            problems.append("protocol_unverified")
        addresses[cid] = _address(row, proof, problems)
        fingerprints[cid] = row.credential_sha256
        covered = names[row.id]
        if not covered:
            problems.append("invalid_model_names")
        active = enabled[row.provider]
        coverage = len(active) if None in covered else len(active.intersection(covered))
        connections[cid] = {
            "provider": row.provider if row.provider in PROVIDERS else "unknown",
            "generic": row.model_names == [],
            "priority": row.priority,
            "is_active": row.is_active,
            "config_ids": [],
            "coverage": coverage,
            "credential_masked": _check_key(row, cipher, problems),
            "blockers": problems,
        }

    pool, winners = _routes(channels, names, connections, loads)

    by_name: dict[tuple[str, str], list[RowMapping]] = defaultdict(list)
    for m in configs:
        by_name[m.provider, m.name].append(m)
    public = {}
    for entry in shared:
        pair = (entry.provider, entry.name)
        matches = by_name[pair]
        local_id = None
        if len(matches) != 1:
            tenant_blockers.append("public_missing_local")
        else:
            local = matches[0]
            local_id = str(local.id)
            references[local.id].extend(references[entry.id])
            hits[local.id, *pair].update(hits[entry.id, *pair])
            if (
                local.is_active != entry.is_active
                or _family(local.type) != _family(entry.type)
                or local.config != entry.config
                or _capabilities(local) != _capabilities(entry)
                or entry.is_deprecated
            ):
                tenant_blockers.append("public_availability_changed")
        public[str(entry.id)] = {"references": references[entry.id], "local_id": local_id}

    group_report: dict[str, Any] = {}
    for group in groups:
        group_report[str(group.id)] = _resolve_group(group, by_name, platform, references, hits)

    platform_names = {name for raw in managed.values() for name in _names(raw)}
    normalized: dict[tuple[str, str], list[str]] = defaultdict(list)
    models: dict[str, Any] = {}
    for model in configs:
        named = (model.provider, model.name)
        generic = (model.provider, None)
        old = pool[named] + pool[generic]
        target = winners.get(generic) or winners.get(named)
        blockers: list[str] = []
        speedbear_manual = model.provider == "speedbear" and target is not None
        if speedbear_manual and (None in platform_names or model.name in platform_names):
            blockers.append("mixed_source")
        review = _review(model, verified_speedbear=speedbear_manual and target not in source_review)
        if review in {"check_source", "check_adapter"}:
            blockers.append("native_or_unknown")
        previous = next(
            (cid for cid in old if "decrypt_failed" not in connections[cid]["blockers"]), None
        )
        recent = [str(cid) for cid in sorted(hits[model.id, model.provider, model.name])]
        if any(cid not in connections for cid in recent):
            blockers.append("unknown_recent_channel")
            recent = [cid for cid in recent if cid in connections]
        changes = []
        if target is not None:
            blockers.extend(connections[target]["blockers"])
            prior = set(recent)
            if previous is not None:
                prior.add(previous)
            for label, values in (("address", addresses), ("credential", fingerprints)):
                if any(values.get(cid) != values[target] for cid in prior):
                    changes.append(label)
            blockers.extend(_check_target(model_proofs.get(str(model.id), {}), review, target))
        if model.model_id is not None and (
            model.is_deprecated
            or model.provider != model.base_provider
            or model.name != model.base_name
            or _family(model.type) != _family(model.base_type)
        ):
            blockers.append("catalog_unavailable")
        if not model.name.strip():
            blockers.append("invalid_name")
        if len(by_name[model.provider, model.name]) > 1:
            blockers.append("duplicate")
        if target is None:
            blockers.append("no_channel")
        else:
            normalized[target, model.name.strip().lower()].append(str(model.id))
            connections[target]["config_ids"].append(str(model.id))
        models[str(model.id)] = {
            "provider": model.provider if model.provider in PROVIDERS else "unknown",
            "blockers": list(dict.fromkeys(blockers)),
            "review": review,
            "references": references[model.id],
            "catalog_id": str(model.model_id) if model.model_id else None,
            "is_active": model.is_active,
            "old_preferred": previous,
            "recent_hits": recent,
            "changes": changes,
            "suggested": target,
            "lost_candidates": [cid for cid in old if cid != target],
        }
    for ids in normalized.values():
        if len(ids) > 1:
            for mid in ids:
                models[mid]["blockers"].append("name_conflict")

    for entry in (*configs, *groups):
        if entry.type != "embedding":
            continue
        eid = str(entry.id)
        is_group = entry.provider == "composite"
        item = group_report[eid] if is_group else models[eid]
        mids = [mid for mid in item["members"] if mid in models] if is_group else [eid]
        if not mids:
            continue
        if not _indexes_verified(
            entry, item, mids, index_proofs.get(eid, {}), indexes, model_proofs, platform, managed
        ):
            item["blockers"].append("index_unverified")

    result = {
        "snapshot_version": snapshot,
        "blockers": tenant_blockers,
        "tenant_id": str(tenant_id),
        "models": models,
        "connections": connections,
        "flag_mismatches": mismatches,
        "invalid_references": invalid,
        "catalog_review": catalog_review,
        "public_dependencies": public,
        "source_review": sorted(source_review),
        "groups": group_report,
        "can_migrate": not tenant_blockers
        and not any(
            m["blockers"] for m in (*models.values(), *connections.values(), *group_report.values())
        ),
    }
    result["preview_version"] = _version([result, evidence])
    return result
