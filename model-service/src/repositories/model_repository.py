import logging
import uuid
from collections.abc import Sequence
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, case, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.sql.elements import ColumnElement

from ..errors import BizCode, BusinessException
from ..models.models_model import (
    LEGACY_CHAT_TYPE,
    LLM_FAMILY_TYPES,
    ModelBase,
    ModelConfig,
    ModelProvider,
    ModelType,
)
from ..schemas.model_schema import ModelBaseQuery, ModelConfigQuery, ModelConfigQueryNew

# 获取数据库专用日志器
db_logger = logging.getLogger("database")


def _model_type_rank(column):
    """类型展示序（/models、/models/new、model_plaza 同序）：llm/chat 同序（chat 为存量
    归一口径）→ embedding → rerank → image → video → 表外预留 6。"""
    return case(
        (column.in_(LLM_FAMILY_TYPES), 1),
        (column == ModelType.EMBEDDING.value, 2),
        (column == ModelType.RERANK.value, 3),
        (column == ModelType.IMAGE.value, 4),
        (column == ModelType.VIDEO.value, 5),
        else_=6,
    )


def _model_config_display_order():
    """模型配置列表展示序（/models、/models/new 一致）：
    未弃用优先 → 启用优先（未启用但可用紧随其后的位置）→ 类型序 → created_at 新者优先。

    弃用态在 model_bases（组合行 model_id 空 → 子查询 NULL → 非弃用）。
    """
    deprecated_rank = case(
        (
            select(ModelBase.is_deprecated)
            .where(ModelBase.id == ModelConfig.model_id)
            .scalar_subquery()
            .is_(True),
            1,
        ),
        else_=0,
    )
    return (
        deprecated_rank.asc(),
        ModelConfig.is_active.desc(),
        _model_type_rank(ModelConfig.type).asc(),
        ModelConfig.created_at.desc().nullslast(),
    )


_VISIBLE_CONFIG = and_(
    ModelConfig.custom_removed_at.is_(None),
    or_(ModelConfig.custom_channel_id.is_(None), ModelConfig.type != ""),
)


def listed_or_unmanaged_filter() -> ColumnElement[bool]:
    """Tenant-visible model configs: listed catalog models plus unmanaged configs.

    TE listing_status only governs the SpeedBear managed catalog. Custom models,
    composite models and legacy provider presets keep their previous visibility.
    """
    return or_(
        ModelConfig.model_id.is_(None),
        ModelConfig.model_base.has(
            or_(
                and_(
                    ModelBase.provider != ModelProvider.SPEEDBEAR.value,
                    ModelBase.upstream_catalog_id.is_(None),
                ),
                ModelBase.listing_status == "listed",
            )
        ),
    )


def _type_filter(types: Sequence[str]):
    match = ModelConfig.type.in_(types)
    if ModelType.LLM in types:
        return or_(match, and_(ModelConfig.custom_channel_id.is_not(None), ModelConfig.type == LEGACY_CHAT_TYPE))
    return match


class ModelConfigRepository:
    """模型配置Repository"""

    @staticmethod
    def get_by_id(db: Session, model_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> Optional[ModelConfig]:
        """根据ID获取模型配置"""
        db_logger.debug(f"根据ID查询模型配置: model_id={model_id}, tenant_id={tenant_id}")

        try:
            # model_base supplies the derived is_deprecated flag.
            query = db.query(ModelConfig).options(
                joinedload(ModelConfig.model_base),
            ).filter(ModelConfig.id == model_id, _VISIBLE_CONFIG)

            # 添加租户过滤
            if tenant_id:
                query = query.filter(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )

            model = query.first()

            if model:
                db_logger.debug(f"模型配置查询成功: {model.name} (ID: {model_id})")
            else:
                db_logger.debug(f"模型配置不存在: model_id={model_id}")
            return model
        except Exception as e:
            db_logger.error(f"根据ID查询模型配置失败: model_id={model_id} - {str(e)}")
            raise

    @staticmethod
    async def get_by_id_async(db: AsyncSession, model_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> Optional[ModelConfig]:
        """Async version of get_by_id — uses select() for AsyncSession compatibility."""

        try:
            # model_base supplies the derived is_deprecated flag.
            query = select(ModelConfig).options(
                joinedload(ModelConfig.model_base),
            ).filter(ModelConfig.id == model_id, _VISIBLE_CONFIG)

            if tenant_id:
                query = query.filter(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public,
                    )
                )

            result = await db.execute(query)
            model = result.scalars().first()

            if model:
                db_logger.debug(f"模型配置查询成功(异步): {model.name} (ID: {model_id})")
            else:
                db_logger.debug(f"模型配置不存在(异步): model_id={model_id}")
            return model
        except Exception as e:
            db_logger.error(f"根据ID查询模型配置失败(异步): model_id={model_id} - {str(e)}")
            raise

    @staticmethod
    def get_by_name(db: Session, name: str, provider: str | None = None, tenant_id: uuid.UUID | None = None) -> Optional[ModelConfig]:
        """根据名称和供应商获取模型配置"""
        db_logger.debug(f"根据名称查询模型配置: name={name}, provider={provider}, tenant_id={tenant_id}")
        
        try:
            query = db.query(ModelConfig).filter(
                ModelConfig.name == name, ModelConfig.custom_channel_id.is_(None), _VISIBLE_CONFIG
            )
            
            # 添加供应商过滤
            if provider:
                query = query.filter(ModelConfig.provider == provider)
            
            # 添加租户过滤
            if tenant_id:
                query = query.filter(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )
            
            model = query.first()
            if model:
                db_logger.debug(f"模型配置查询成功: {model.name}")
            return model
        except Exception as e:
            db_logger.error(f"根据名称查询模型配置失败: name={name}, provider={provider} - {str(e)}")
            raise

    @staticmethod
    def search_by_name(db: Session, name: str, tenant_id: uuid.UUID | None = None, limit: int = 10) -> List[ModelConfig]:
        """按名称模糊匹配获取模型配置列表
        
        Args:
            name: 模型名称关键词（模糊匹配）
            tenant_id: 租户ID
            limit: 返回数量上限
        Returns:
            模型配置列表
        """
        db_logger.debug(f"按名称模糊查询模型配置: name~{name}, tenant_id={tenant_id}, limit={limit}")
        try:
            query = db.query(ModelConfig).filter(ModelConfig.name.ilike(f"%{name}%"), _VISIBLE_CONFIG)
            
            # 添加租户过滤
            if tenant_id:
                query = query.filter(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )
            
            models = query.order_by(ModelConfig.name).limit(limit).all()
            db_logger.debug(f"模糊查询成功: 返回数量={len(models)}")
            return models
        except Exception as e:
            db_logger.error(f"按名称模糊查询模型配置失败: name~{name} - {str(e)}")
            raise

    @staticmethod
    def list_validation_candidates(
        db: Session, *, provider: str, tenant_id: uuid.UUID
    ) -> List[ModelConfig]:
        """provider 级密钥校验锚点候选：租户可见（本租户/公开）+ 同供应商 + 非组合。

        D4 排序（非废弃优先 / 类型序 / created_at desc）在内存完成（租户模型量有界），
        见 model_channel_service._pick_validation_anchor。
        """
        db_logger.debug(f"查询密钥校验锚点候选: provider={provider}, tenant_id={tenant_id}")
        try:
            stmt = (
                select(ModelConfig)
                .options(joinedload(ModelConfig.model_base))
                .where(
                    ModelConfig.provider == provider,
                    ModelConfig.custom_channel_id.is_(None),
                    ModelConfig.provider != ModelProvider.COMPOSITE,
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public,
                    ),
                )
            )
            rows = list(db.execute(stmt).scalars().all())
            db_logger.debug(f"密钥校验锚点候选查询成功: 数量={len(rows)}")
            return rows
        except Exception as e:
            db_logger.error(f"查询密钥校验锚点候选失败: provider={provider} - {str(e)}")
            raise

    @staticmethod
    def get_list(db: Session, query: ModelConfigQuery, tenant_id: uuid.UUID | None = None) -> List[ModelConfig]:
        """获取模型配置列表（全量，不分页）。"""
        db_logger.debug(f"查询模型配置列表: {query.model_dump()}, tenant_id={tenant_id}")

        try:
            # 构建查询条件
            filters = [_VISIBLE_CONFIG, listed_or_unmanaged_filter()]

            # 添加租户过滤（查询本租户的模型或公开模型）
            if tenant_id:
                filters.append(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )

            if query.type:
                filters.append(_type_filter(query.type))

            if query.is_active is not None:
                filters.append(ModelConfig.is_active == query.is_active)

            if query.is_public is not None:
                filters.append(ModelConfig.is_public == query.is_public)

            if query.search:
                search_filter = or_(
                    ModelConfig.name.ilike(f"%{query.search}%"),
                    # ModelConfig.description.ilike(f"%{query.search}%")
                )
                filters.append(search_filter)

            # provider 归属以 config 行为准（渠道为凭据覆盖，无渠道的模型也须可见）
            if query.provider:
                filters.append(ModelConfig.provider == query.provider)

            # 构建基础查询
            base_query = db.query(ModelConfig).options(
                joinedload(ModelConfig.model_base),
            )

            if filters:
                base_query = base_query.filter(and_(*filters))

            # 不分页，全量取行（is_available 过滤需探测派生，由服务层内存完成）
            models = base_query.order_by(*_model_config_display_order()).all()

            db_logger.debug(f"模型配置列表查询成功: 行数={len(models)}, type筛选={query.type}")
            return models

        except Exception as e:
            db_logger.error(f"查询模型配置列表失败: {str(e)}")
            raise

    @staticmethod
    def get_list_new(db: Session, query: ModelConfigQueryNew, tenant_id: uuid.UUID | None = None) -> tuple[
        dict[str, list[ModelConfig]], Any]:
        """获取模型配置列表"""
        db_logger.debug(f"查询模型配置列表: {query.model_dump()}, tenant_id={tenant_id}")
        
        try:
            # 构建查询条件
            filters = [_VISIBLE_CONFIG, listed_or_unmanaged_filter()]
            
            # 添加租户过滤（查询本租户的模型或公开模型）
            if tenant_id:
                filters.append(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )
            
            if query.type:
                filters.append(_type_filter(query.type))
            
            if query.is_active is not None:
                filters.append(ModelConfig.is_active == query.is_active)
            
            if query.is_public is not None:
                filters.append(ModelConfig.is_public == query.is_public)

            if query.is_composite is not None:
                composite_predicate = ModelConfig.provider == ModelProvider.COMPOSITE
                filters.append(
                    composite_predicate if query.is_composite else ~composite_predicate
                )
            
            if query.provider:
                filters.append(ModelConfig.provider == query.provider)
            
            if query.search:
                search_filter = ModelConfig.name.ilike(f"%{query.search}%")
                filters.append(search_filter)
            
            # 构建基础查询
            base_query = db.query(ModelConfig).options(
                joinedload(ModelConfig.model_base),
            )

            if filters:
                base_query = base_query.filter(and_(*filters))

            # 获取总数
            total = base_query.count()

            # 展示序兼 canonical 选取（§13.1 同名口径：展示行 = 运行期命中行）：
            # 未弃用 → 启用 → 类型序 → 新者，排序首行即 canonical
            query_results = base_query.order_by(*_model_config_display_order()).all()

            provider_groups: Dict[str, List[ModelConfig]] = {}
            seen_keys: set = set()
            for model_config in query_results:
                key = (model_config.provider, model_config.name, model_config.custom_channel_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                provider_groups.setdefault(model_config.provider, []).append(model_config)
            
            db_logger.debug(
                f"模型配置列表查询成功: 总数={total}, "
                f"分组数={len(provider_groups)}, "
                f"各分组模型数={[len(v) for v in provider_groups.values()]}, "
                f"type筛选={query.type}")
            return provider_groups, total
            
        except Exception as e:
            db_logger.error(f"查询模型配置列表失败(按provider分组/无分页): {str(e)}")
            raise

    @staticmethod
    def get_by_type(db: Session, model_types: List[ModelType], tenant_id: uuid.UUID | None = None, is_active: bool = True) -> List[ModelConfig]:
        """根据类型获取模型配置，支持多类型查询（枚举成员或裸字符串值）"""
        type_values = [str(getattr(t, "value", t)) for t in model_types]
        db_logger.debug(f"根据类型查询模型配置: types={type_values}, tenant_id={tenant_id}, is_active={is_active}")

        try:
            query = db.query(ModelConfig).options(
                joinedload(ModelConfig.model_base),
            ).filter(_VISIBLE_CONFIG, _type_filter(type_values))

            if tenant_id:
                query = query.filter(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    )
                )

            if is_active:
                query = query.filter(ModelConfig.is_active)

            query = query.filter(ModelConfig.provider != ModelProvider.COMPOSITE)

            models = query.order_by(ModelConfig.created_at.desc()).all()
            db_logger.debug(f"根据类型查询模型配置成功: 数量={len(models)}")
            return models

        except Exception as e:
            db_logger.error(f"根据类型查询模型配置失败: types={model_types} - {str(e)}")
            raise

    @staticmethod
    def get_members_by_provider_names(
        db: Session,
        tenant_id: uuid.UUID,
        provider_names: Sequence[Tuple[str, str]],
    ) -> dict[Tuple[str, str], ModelConfig]:
        """批量查组合成员 config（单查询）：本租户 + 非组合，按 (provider, name) 定位。

        不看 `config.is_active`：启用/禁用是 config 自身状态位，不是成员资格闸门
        （成员可用性由渠道与凭据活跃决定）。同 (provider, name) 多行时优先启用、较新者。
        """
        if not provider_names:
            return {}
        db_logger.debug(f"批量查询组合成员配置: count={len(provider_names)}, tenant_id={tenant_id}")

        try:
            stmt = (
                select(ModelConfig)
                .where(
                    ModelConfig.tenant_id == tenant_id,
                    ModelConfig.provider != ModelProvider.COMPOSITE,
                    ModelConfig.custom_removed_at.is_(None),
                    tuple_(ModelConfig.provider, ModelConfig.name).in_(list(provider_names)),
                )
                .order_by(
                    ModelConfig.custom_channel_id.is_(None).desc(),
                    ModelConfig.is_active.desc(),
                    ModelConfig.created_at.desc().nullslast(),
                )
            )
            rows = db.execute(stmt).scalars().all()
            index: dict[Tuple[str, str], ModelConfig] = {}
            for row in rows:
                index.setdefault((row.provider, row.name), row)
            return index
        except Exception as e:
            db_logger.error(f"批量查询组合成员配置失败: {str(e)}")
            raise

    @staticmethod
    def create(db: Session, model_data: dict) -> ModelConfig:
        """创建模型配置"""
        db_logger.debug(f"创建模型配置: {model_data.get('name')}")
        
        try:
            db_model = ModelConfig(**model_data)
            db.add(db_model)
            
            db_logger.info(f"模型配置已添加到会话: {db_model.name}")
            return db_model
            
        except Exception as e:
            db.rollback()
            db_logger.error(f"创建模型配置失败: {model_data.get('name')} - {str(e)}")
            raise

    @staticmethod
    def update(db: Session, model_id: uuid.UUID, update_data: dict, tenant_id: uuid.UUID | None = None) -> Optional[ModelConfig]:
        """更新模型配置（update_data 由服务层构造：含三新列换算，见 model_service._config_update_payload）"""
        db_logger.debug(f"更新模型配置: model_id={model_id}, tenant_id={tenant_id}")

        try:
            query = db.query(ModelConfig).filter(ModelConfig.id == model_id)

            # 添加租户过滤（只能更新本租户的模型）
            if tenant_id:
                query = query.filter(ModelConfig.tenant_id == tenant_id)

            db_model = query.first()
            if not db_model:
                db_logger.warning(f"模型配置不存在或无权限: model_id={model_id}")
                return None

            # 更新字段
            for field, value in update_data.items():
                setattr(db_model, field, value)
            
            db.commit()
            db.refresh(db_model)
            
            db_logger.info(f"模型配置更新成功: {db_model.name} (ID: {model_id})")
            return db_model
            
        except Exception as e:
            db.rollback()
            db_logger.error(f"更新模型配置失败: model_id={model_id} - {str(e)}")
            raise

    @staticmethod
    def delete(db: Session, model_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> bool:
        """删除模型配置"""
        db_logger.debug(f"删除模型配置: model_id={model_id}, tenant_id={tenant_id}")
        
        try:
            query = db.query(ModelConfig).filter(ModelConfig.id == model_id)
            
            # 添加租户过滤（只能删除本租户的模型）
            if tenant_id:
                query = query.filter(ModelConfig.tenant_id == tenant_id)
            
            db_model = query.first()
            if not db_model:
                db_logger.warning(f"模型配置不存在或无权限: model_id={model_id}")
                return False
            
            # 逻辑删除模型配置
            db_model.is_active = False
            db.commit()
            
            db_logger.info(f"模型配置删除成功（逻辑删除）: model_id={model_id}")
            return True
            
        except Exception as e:
            db.rollback()
            db_logger.error(f"删除模型配置失败: model_id={model_id} - {str(e)}")
            raise

    @staticmethod
    def get_model_config_ids_by_provider(
        db: Session,
        tenant_id: uuid.UUID,
        provider: Any
    ) -> List[uuid.UUID]:
        """根据tenant_id和provider获取model_config_id列表"""
        db_logger.debug(f"查询model_config_id列表: tenant_id={tenant_id}, provider={provider}")
        
        try:
            # 按租户和供应商查询模型配置。
            model_config_ids = db.query(ModelConfig.id).filter(
                and_(
                    or_(
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.is_public
                    ),
                    ModelConfig.provider == provider,
                    ModelConfig.provider != ModelProvider.COMPOSITE
                )
            ).all()

            db_logger.debug(f"查询成功: 数量={len(model_config_ids)}")
            return [row[0] for row in model_config_ids]
            
        except Exception as e:
            db_logger.error(f"查询model_config_id列表失败: {str(e)}")
            raise


class ModelBaseRepository:
    """基础模型Repository"""

    @staticmethod
    def get_by_id(db: Session, model_base_id: uuid.UUID) -> Optional['ModelBase']:
        return db.query(ModelBase).filter(ModelBase.id == model_base_id).first()

    @staticmethod
    def get_list(db: Session, query: 'ModelBaseQuery') -> List['ModelBase']:
        
        # Legacy plaza projection stays community-only; gateway catalog rows belong to /plaza.
        filters = [ModelBase.upstream_catalog_id.is_(None)]
        if query.type:
            filters.append(ModelBase.type == query.type)
        if query.provider:
            filters.append(ModelBase.provider == query.provider)
        if query.is_official is not None:
            filters.append(ModelBase.is_official == query.is_official)
        if query.is_deprecated is not None:
            filters.append(ModelBase.is_deprecated == query.is_deprecated)
        if query.search:
            filters.append(or_(
                ModelBase.name.ilike(f"%{query.search}%"),
                # ModelBase.description.ilike(f"%{query.search}%")
            ))
        
        q = db.query(ModelBase)
        if filters:
            q = q.filter(and_(*filters))

        # 广场排序（G4/D13.9）：未下线优先 → 接口族分组 → 组内热度 → 新旧兜底
        return q.order_by(
            ModelBase.is_deprecated.asc(),
            _model_type_rank(ModelBase.type).asc(),
            ModelBase.add_count.desc(),
            ModelBase.created_at.desc().nullslast(),
        ).all()

    @staticmethod
    def create(db: Session, data: dict) -> 'ModelBase':
        model_base = ModelBase(**data)
        db.add(model_base)
        return model_base

    @staticmethod
    def get_by_name_and_provider(db: Session, name: str, provider: str) -> Optional['ModelBase']:
        return db.query(ModelBase).filter(
            ModelBase.name == name,
            ModelBase.provider == provider
        ).first()

    @staticmethod
    def get_by_name_provider_type(db: Session, name: str, provider: str, model_type: str) -> Optional['ModelBase']:
        """广场收录判定（(name, provider, type) 三元组，供自定义模型入口守卫用）。"""
        return db.query(ModelBase).filter(
            ModelBase.name == name,
            ModelBase.provider == provider,
            ModelBase.type == model_type
        ).first()

    @staticmethod
    def update(db: Session, model_base_id: uuid.UUID, data: dict) -> Optional['ModelBase']:
        model_base = db.get(ModelBase, model_base_id, with_for_update=True, populate_existing=True)
        if not model_base:
            return None
        if "name" in data and data["name"] != model_base.name:
            bound = db.query(ModelConfig.id).filter(
                ModelConfig.model_id == model_base_id,
                ModelConfig.custom_channel_id.isnot(None),
                ModelConfig.custom_removed_at.is_(None),
            ).first()
            if bound is not None:
                raise BusinessException("模型已绑定专用连接，不能修改调用名称", BizCode.RESOURCE_IN_USE)
        for key, value in data.items():
            setattr(model_base, key, value)
        
        # 同步更新绑定的非组合模型配置
        if any(k in data for k in ['name', 'description', 'logo']):
            values = {k: v for k, v in data.items() if k in ("name", "description", "logo")}
            db.execute(
                update(ModelConfig).where(
                    ModelConfig.model_id == model_base_id,
                    ModelConfig.provider != ModelProvider.COMPOSITE,
                ).values(**values).execution_options(synchronize_session=False)
            )

        return model_base

    @staticmethod
    def delete(db: Session, model_base_id: uuid.UUID) -> bool:
        model_base = db.query(ModelBase).filter(ModelBase.id == model_base_id).first()
        if not model_base:
            return False
        db.delete(model_base)
        return True

    @staticmethod
    def increment_add_count(db: Session, model_base_id: uuid.UUID) -> bool:
        model_base = db.query(ModelBase).filter(ModelBase.id == model_base_id).first()
        if not model_base:
            return False
        model_base.add_count += 1
        return True

    @staticmethod
    def check_added_by_tenant(db: Session, model_base_id: uuid.UUID, tenant_id: uuid.UUID) -> bool:
        return db.query(ModelConfig).filter(
            ModelConfig.model_id == model_base_id,
            or_(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.is_public.is_(True),
            ),
            ModelConfig.custom_removed_at.is_(None),
        ).first() is not None

    @staticmethod
    def get_added_model_ids(
        db: Session, tenant_id: uuid.UUID, model_base_ids: List[uuid.UUID]
    ) -> set:
        """批量返回租户已添加的基础模型ID集合（替代列表场景逐行 check_added_by_tenant）。"""
        if not model_base_ids:
            return set()
        rows = db.query(ModelConfig.model_id).filter(
            ModelConfig.model_id.in_(model_base_ids),
            ModelConfig.custom_removed_at.is_(None),
            or_(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.is_public.is_(True),
            ),
        ).distinct().all()
        return {row[0] for row in rows}
