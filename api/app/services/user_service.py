import datetime
import json
import secrets
import string

from pydantic import EmailStr
from sqlalchemy.orm import Session
import uuid

from app.core.utils.datetime_utils import utcnow_naive
from app.aioRedis import aio_redis_set, aio_redis_get, aio_redis_delete
from app.invalidation_notify import notify_user_sync, notify_user_async
from app.models import Workspace
from app.models.user_model import User
from app.repositories import user_repository
from app.schemas.user_schema import UserCreate
from app.schemas.tenant_schema import TenantCreate
from app.services.email_service import send_email
from app.services.tenant_service import TenantService
from app.services.session_service import SessionService
from app.core.security import get_password_hash, verify_password
from app.core.config import settings
from app.core.logging_config import get_business_logger
from app.core.exceptions import BusinessException, PermissionDeniedException
from app.core.error_codes import BizCode
# from app.services import workspace_service
# from app.schemas.workspace_schema import WorkspaceCreate

# 获取业务逻辑专用日志器
business_logger = get_business_logger()


def create_initial_superuser(db: Session):
    business_logger.info("检查并创建初始超级用户")
    
    superuser = user_repository.get_superuser(db)
    if superuser:
        business_logger.info("超级用户已存在，跳过创建")
        return
    
    user_in = UserCreate(
            username=settings.FIRST_SUPERUSER_USERNAME,
            email=settings.FIRST_SUPERUSER_EMAIL,
            password=settings.FIRST_SUPERUSER_PASSWORD,
        )

    try:
        business_logger.debug("开始创建初始租户")
         # Create a default tenant for the superuser
        default_tenant = TenantCreate(
            name=f"{user_in.username}'s Tenant",
            description=f"Default tenant for {user_in.username}",
        )
        # Create tenant service and create tenant with user assignment
        tenant_service = TenantService(db)
        tenant =  tenant_service.create_tenant(default_tenant)
        db.flush()
        business_logger.debug("开始创建初始超级用户")
        
        hashed_password = get_password_hash(user_in.password)
        superuser = user_repository.create_user(
            db=db, user=user_in, hashed_password=hashed_password, is_superuser=True, 
            tenant_id=tenant.id
        )
        db.commit()
        db.refresh(superuser)
        business_logger.info(f"初始超级用户创建成功: {superuser.username} (ID: {superuser.id})")
        return superuser
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"初始超级用户创建失败: {str(e)}")
        db.rollback()
        raise BusinessException(
            f"初始超级用户创建失败: {str(e)}", 
            code=BizCode.DB_ERROR,
            context={"username": user_in.username, "email": user_in.email},
            cause=e
        )


def create_user(db: Session, user: UserCreate, workspace: Workspace) -> User:
    business_logger.info(f"创建用户: {user.username}, email: {user.email}")
    
    try:
        # 检查邮箱是否已注册（邮箱保持唯一）
        business_logger.debug(f"检查邮箱是否已注册: {user.email}")
        db_user_by_email = user_repository.get_user_by_email(db, email=user.email)
        if db_user_by_email:
            business_logger.warning(f"邮箱已注册: {user.email}")
            raise BusinessException(
                "邮箱已注册",
                code=BizCode.USER_EMAIL_ALREADY_EXISTS,
                context={"email": user.email, "username": user.username}
            )

        # 创建普通用户，需要有默认租户
        business_logger.debug(f"开始创建用户: {user.username}")
        hashed_password = get_password_hash(user.password)
        
        new_user = user_repository.create_user(
            db=db, user=user, hashed_password=hashed_password, 
            tenant_id=workspace.tenant_id, is_superuser=False
        )

        db.commit()
        db.refresh(new_user)
        business_logger.info(f"用户创建成功: {new_user.username} (ID: {new_user.id})")
        # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
        notify_user_sync(str(new_user.id))
        return new_user
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"用户创建失败: {user.username} - {str(e)}")
        db.rollback()
        raise BusinessException(
            f"用户创建失败: {user.username} - {str(e)}", 
            code=BizCode.DB_ERROR,
            context={"username": user.username, "email": user.email},
            cause=e
        )


def create_superuser(db: Session, user: UserCreate, current_user: User) -> User:
    business_logger.info(f"创建超级管理员: {user.username}, email: {user.email}")
    
    # 检查当前用户是否为超级管理员
    from app.core.permissions import permission_service, Subject
    
    subject = Subject.from_user(current_user)
    try:
        permission_service.check_superuser(
            subject,
            error_message="只有超级管理员才能创建超级管理员用户"
        )
    except PermissionDeniedException as e:
        business_logger.warning(f"非超级管理员尝试创建超级管理员用户: {user.username}")
        raise BusinessException(
            str(e), 
            code=BizCode.FORBIDDEN,
            context={
                "current_user_id": str(current_user.id),
                "current_user_username": current_user.username,
                "target_username": user.username
            }
        )
    
    try:
        # 检查邮箱是否已注册（邮箱保持唯一）
        business_logger.debug(f"检查邮箱是否已注册: {user.email}")
        db_user_by_email = user_repository.get_user_by_email(db, email=user.email)
        if db_user_by_email:
            business_logger.warning(f"邮箱已注册: {user.email}")
            raise BusinessException(
                "邮箱已注册",
                code=BizCode.USER_EMAIL_ALREADY_EXISTS,
                context={
                    "email": user.email,
                    "username": user.username,
                    "created_by": str(current_user.id)
                }
            )

        # 创建超级管理员用户并加入当前用户的租户
        business_logger.debug(f"开始创建超级管理员: {user.username}")
        hashed_password = get_password_hash(user.password)
        
        new_user = user_repository.create_user(
            db=db, user=user, hashed_password=hashed_password, 
            tenant_id=current_user.tenant_id, is_superuser=True
        )

        db.commit()
        db.refresh(new_user)
        business_logger.info(f"超级管理员创建成功: {new_user.username} (ID: {new_user.id}), 已加入租户: {current_user.tenant_id}")
        return new_user
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"超级管理员创建失败: {user.username} - {str(e)}")
        db.rollback()
        raise BusinessException(
            f"超级管理员创建失败: {user.username} - {str(e)}", 
            code=BizCode.DB_ERROR,
            context={
                "username": user.username, 
                "email": user.email,
                "created_by": str(current_user.id),
                "tenant_id": str(current_user.tenant_id)
            },
            cause=e
        )


def deactivate_user(db: Session, user_id_to_deactivate: uuid.UUID, current_user: User) -> User:
    business_logger.info(f"停用用户: user_id={user_id_to_deactivate}, 操作者: {current_user.username}")
    
    try:
        # 查找用户
        business_logger.debug(f"查找待停用用户: {user_id_to_deactivate}")
        db_user = user_repository.get_user_by_id(
            db, user_id=user_id_to_deactivate, tenant_id=current_user.tenant_id
        )
        if not db_user:
            business_logger.warning(f"用户不存在: {user_id_to_deactivate}")
            raise BusinessException(
                "用户不存在", 
                code=BizCode.USER_NOT_FOUND,
                context={"user_id": str(user_id_to_deactivate)}
            )

        # 不能停用自己（产品口径；重置自己密码仍允许走 admin/change-password）
        if db_user.id == current_user.id:
            from app.i18n.service import t
            business_logger.warning(f"用户尝试停用自己: {current_user.username} (ID: {current_user.id})")
            raise BusinessException(
                t("users.errors.cannot_deactivate_self"),
                code=BizCode.FORBIDDEN,
                context={"user_id": str(user_id_to_deactivate)}
            )
        
        # 权限检查 using permission service
        from app.core.permissions import permission_service, Subject, Resource, Action
        
        subject = Subject.from_user(current_user)
        resource = Resource.from_user(db_user)
        
        try:
            permission_service.require_permission(
                subject,
                Action.DEACTIVATE,
                resource,
                error_message="没有权限停用该用户"
            )
        except PermissionDeniedException as e:
            business_logger.warning(f"权限不足: 用户 {current_user.username} 尝试停用用户 {user_id_to_deactivate}")
            raise BusinessException(
                str(e), 
                code=BizCode.FORBIDDEN,
                context={
                    "current_user_id": str(current_user.id),
                    "current_user_username": current_user.username,
                    "target_user_id": str(user_id_to_deactivate)
                }
            )
        # 检查用户类型，如果是超级管理员，判断一下不是唯一的一个
        if db_user.is_superuser:
            is_only_superuser = user_repository.check_superuser_only(
                db, tenant_id=current_user.tenant_id
            )
            if is_only_superuser:
                business_logger.warning(f"停用超级管理员用户: {db_user.username} (ID: {user_id_to_deactivate})")
                raise BusinessException(
                    "不能停用唯一的超级管理员用户", 
                    code=BizCode.FORBIDDEN,
                    context={
                        "user_id": str(user_id_to_deactivate),
                        "username": db_user.username
                    }
                )

        # 检查是否为租户联系人
        from app.models.tenant_model import Tenants
        tenant = db.query(Tenants).filter(Tenants.id == db_user.tenant_id).first()
        if tenant and tenant.contact_email and tenant.contact_email == db_user.email:
            business_logger.warning(f"尝试停用租户联系人: {db_user.email}, tenant_id={db_user.tenant_id}")
            raise BusinessException(
                "该管理员是租户联系人，请先在租户信息中更换联系邮箱，再禁用此管理员",
                code=BizCode.FORBIDDEN,
                context={
                    "user_id": str(user_id_to_deactivate),
                    "tenant_id": str(db_user.tenant_id)
                }
            )

        # 停用用户
        business_logger.debug(f"执行用户停用: {db_user.username} (ID: {user_id_to_deactivate})")
        db_user.is_active = False
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
        business_logger.info(f"用户停用成功: {db_user.username} (ID: {user_id_to_deactivate})")
        # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
        notify_user_sync(str(user_id_to_deactivate))
        return db_user
    except Exception as e:
        business_logger.error(f"用户停用失败: user_id={user_id_to_deactivate} - {str(e)}")
        db.rollback()
        if isinstance(e, BusinessException):
            raise e
        raise BusinessException(f"{str(e)}", code=BizCode.DB_ERROR)

def activate_user(db: Session, user_id_to_activate: uuid.UUID, current_user: User) -> User:
    business_logger.info(f"激活用户: user_id={user_id_to_activate}, 操作者: {current_user.username}")
    
    try:
        # 查找用户
        business_logger.debug(f"查找待激活用户: {user_id_to_activate}")
        db_user = user_repository.get_user_by_id_regardless_active(
            db,
            user_id=user_id_to_activate,
            tenant_id=current_user.tenant_id,
        )
        if not db_user:
            business_logger.warning(f"用户不存在: {user_id_to_activate}")
            raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
        
        # 权限检查 using permission service
        from app.core.permissions import permission_service, Subject, Resource, Action
        
        subject = Subject.from_user(current_user)
        resource = Resource.from_user(db_user)
        
        try:
            permission_service.require_permission(
                subject,
                Action.ACTIVATE,
                resource,
                error_message="没有权限激活该用户"
            )
        except PermissionDeniedException as e:
            business_logger.warning(f"权限不足: 用户 {current_user.username} 尝试激活用户 {user_id_to_activate}")
            raise BusinessException(str(e), code=BizCode.FORBIDDEN)

        # 激活用户
        business_logger.debug(f"执行用户激活: {db_user.username} (ID: {user_id_to_activate})")
        db_user.is_active = True
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
        business_logger.info(f"用户激活成功: {db_user.username} (ID: {user_id_to_activate})")
        # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
        notify_user_sync(str(user_id_to_activate))
        return db_user
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"用户激活失败: user_id={user_id_to_activate} - {str(e)}")
        db.rollback()
        raise BusinessException(f"用户激活失败: user_id={user_id_to_activate} - {str(e)}", code=BizCode.DB_ERROR)


def get_user(db: Session, user_id: uuid.UUID, current_user: User) -> User:
    business_logger.info(f"获取用户信息: user_id={user_id}, 操作者: {current_user.username}")
    
    try:
        # 查找用户
        business_logger.debug(f"查找用户: {user_id}")
        # 详情读用不过滤 is_active 的查询：用户详情里承载「启用/禁用」按钮，
        # 若按 is_active 过滤，账号一停用就查不到、也点不到启用（死锁）。
        db_user = user_repository.get_user_by_id_regardless_active(
            db,
            user_id=user_id,
            tenant_id=current_user.tenant_id,
        )
        if db_user is not None and db_user.tenant is not None and not db_user.tenant.is_active:
            # 租户被停用时仍按不存在处理，与 get_user_by_id 的口径一致
            db_user = None
        if not db_user:
            business_logger.warning(f"用户不存在: {user_id}")
            raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
        
        # 权限检查 using permission service
        from app.core.permissions import permission_service, Subject, Resource, Action
        
        subject = Subject.from_user(current_user)
        resource = Resource.from_user(db_user)
        
        try:
            permission_service.require_permission(
                subject,
                Action.READ,
                resource,
                error_message="没有权限获取该用户信息"
            )
        except PermissionDeniedException as e:
            business_logger.warning(f"权限不足: 用户 {current_user.username} 尝试获取用户 {user_id} 信息")
            raise BusinessException(str(e), code=BizCode.FORBIDDEN)

        # 返回用户信息
        business_logger.debug(f"返回用户信息: {db_user.username} (ID: {user_id})")
        return db_user
    except BusinessException:
        raise
    except Exception as e:
        business_logger.error(f"获取用户信息失败: user_id={user_id} - {str(e)}")
        raise BusinessException(f"获取用户信息失败: user_id={user_id} - {str(e)}", code=BizCode.DB_ERROR)


def get_tenant_superusers(db: Session, current_user: User, include_inactive: bool = True) -> list[User]:
    """获取当前租户下的超管账号列表"""
    business_logger.info(f"获取租户超管列表: tenant_id={current_user.tenant_id}, 请求者: {current_user.username}, include_inactive={include_inactive}") 
    
    try:
        # 检查当前用户是否有权限查看（只有超管才能查看超管列表）
        from app.core.permissions import permission_service, Subject
        
        subject = Subject.from_user(current_user)
        try:
            permission_service.check_superuser(
                subject,
                error_message="只有超级管理员才能查看超管列表"
            )
        except PermissionDeniedException as e:
            business_logger.warning(f"非超级管理员尝试查看超管列表: {current_user.username}")
            raise BusinessException(str(e), code=BizCode.FORBIDDEN)
        
        # 检查用户是否有租户
        if not current_user.tenant_id:
            business_logger.warning(f"用户没有租户信息: {current_user.username}")
            raise BusinessException("用户没有租户信息", code=BizCode.TENANT_NOT_FOUND)
        
        # 获取租户下的超管列表
        business_logger.debug(f"查询租户超管: tenant_id={current_user.tenant_id}, include_inactive={include_inactive}")
        is_active_filter = None if include_inactive else True
        superusers = user_repository.get_superusers_by_tenant(
            db=db, 
            tenant_id=current_user.tenant_id, 
            is_active=is_active_filter
        )
        
        business_logger.info(f"租户超管查询成功: tenant_id={current_user.tenant_id}, count={len(superusers)}")
        return superusers

    except BusinessException:
        raise
    except Exception as e:
        business_logger.error(f"获取租户超管列表失败: tenant_id={current_user.tenant_id} - {str(e)}")
        raise BusinessException(f"获取租户超管列表失败: tenant_id={current_user.tenant_id} - {str(e)}", code=BizCode.DB_ERROR)


def update_last_login_time(db: Session, user_id: uuid.UUID) -> User:
    """更新用户的最后登录时间"""
    business_logger.info(f"更新用户最后登录时间: user_id={user_id}")
    
    try:
        # 获取用户
        db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
        if not db_user:
            business_logger.warning(f"用户不存在: {user_id}")
            raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
        
        # 更新最后登录时间
        db_user.last_login_at = utcnow_naive()
        db.commit()
        db.refresh(db_user)
        
        business_logger.info(f"用户最后登录时间更新成功: {db_user.username} (ID: {user_id})")
        return db_user
        
    except (BusinessException, PermissionDeniedException):
        raise
    except Exception as e:
        business_logger.error(f"更新用户最后登录时间失败: user_id={user_id} - {str(e)}")
        db.rollback()
        raise


async def change_password(db: Session, user_id: uuid.UUID, old_password: str, new_password: str, current_user: User) -> User:
    """普通用户修改自己的密码"""
    from app.i18n.service import t
    
    business_logger.info(f"用户修改密码请求: user_id={user_id}, current_user={current_user.id}")
    
    # 检查权限：只能修改自己的密码
    if current_user.id != user_id:
        business_logger.warning(f"用户尝试修改他人密码: current_user={current_user.id}, target_user={user_id}")
        raise PermissionDeniedException(t("auth.password.change_failed"))
    
    try:
        # 获取用户
        db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
        if not db_user:
            business_logger.warning(f"用户不存在: {user_id}")
            raise BusinessException(t("auth.user.not_found"), code=BizCode.USER_NOT_FOUND)
        
        # 验证旧密码
        if not verify_password(old_password, db_user.hashed_password):
            business_logger.warning(f"用户旧密码验证失败: {user_id}")
            raise BusinessException(t("auth.password.incorrect"), code=BizCode.VALIDATION_FAILED)
        
        # 更新密码
        db_user.hashed_password = get_password_hash(new_password)
        db.commit()
        db.refresh(db_user)
        
        # 使所有旧 tokens 失效
        await SessionService.invalidate_all_user_tokens(str(user_id))
        
        business_logger.info(f"用户密码修改成功: {db_user.username} (ID: {user_id})")
        # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
        await notify_user_async(str(user_id))
        return db_user
        
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"修改用户密码失败: user_id={user_id} - {str(e)}")
        db.rollback()
        raise BusinessException(t("auth.password.change_failed"), code=BizCode.DB_ERROR)


async def admin_change_password(db: Session, target_user_id: uuid.UUID, new_password: str = None, current_user: User = None) -> tuple[User, str]:
    """
    超级管理员修改指定用户的密码
    
    Args:
        db: 数据库会话
        target_user_id: 目标用户ID
        new_password: 新密码，如果为None则自动生成随机密码
        current_user: 当前用户（超级管理员）
        
    Returns:
        tuple[User, str]: (更新后的用户对象, 实际使用的密码)
    """
    from app.i18n.service import t
    
    business_logger.info(f"管理员修改用户密码请求: admin={current_user.id}, target_user={target_user_id}")
    
    # 检查权限：只有超级管理员可以修改他人密码
    from app.core.permissions import permission_service, Subject
    
    subject = Subject.from_user(current_user)
    try:
        permission_service.check_superuser(
            subject,
            error_message=t("auth.password.change_failed")
        )
    except PermissionDeniedException as e:
        business_logger.warning(f"非超管用户尝试修改他人密码: current_user={current_user.id}")
        raise BusinessException(str(e), code=BizCode.FORBIDDEN)
    
    try:
        # 获取目标用户
        target_user = user_repository.get_user_by_id(
            db=db,
            user_id=target_user_id,
            tenant_id=current_user.tenant_id,
        )
        if not target_user or not current_user.tenant_id or target_user.tenant_id != current_user.tenant_id:
            business_logger.warning(f"目标用户不存在: {target_user_id}")
            raise BusinessException(t("auth.user.not_found"), code=BizCode.USER_NOT_FOUND)
        
        # 如果没有提供新密码，则生成随机密码
        actual_password = new_password if new_password else generate_random_password()
        
        # 更新密码
        target_user.hashed_password = get_password_hash(actual_password)
        db.commit()
        db.refresh(target_user)
        
        # 使所有旧 tokens 失效
        await SessionService.invalidate_all_user_tokens(str(target_user_id))
        
        password_type = "指定密码" if new_password else "随机生成密码"
        business_logger.info(f"管理员修改用户密码成功: admin={current_user.username}, target={target_user.username} (ID: {target_user_id}), 类型={password_type}")
        # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
        await notify_user_async(str(target_user_id))
        return target_user, actual_password
        
    except BusinessException:
        db.rollback()
        raise
    except Exception as e:
        business_logger.error(f"管理员修改用户密码失败: admin={current_user.id}, target_user={target_user_id} - {str(e)}")
        db.rollback()
        raise BusinessException(t("auth.password.change_failed"), code=BizCode.DB_ERROR)


def generate_random_password(length: int = 12) -> str:
    """
    生成随机密码
    
    Args:
        length: 密码长度，默认12位
        
    Returns:
        str: 生成的随机密码
    """
    # 确保密码包含大小写字母、数字和特殊字符
    lowercase = string.ascii_lowercase
    uppercase = string.ascii_uppercase
    digits = string.digits
    special_chars = "!@#$%^&*"
    
    # 确保至少包含每种字符类型
    password = [
        secrets.choice(lowercase),
        secrets.choice(uppercase),
        secrets.choice(digits),
        secrets.choice(special_chars)
    ]
    
    # 填充剩余长度
    all_chars = lowercase + uppercase + digits + special_chars
    for _ in range(length - 4):
        password.append(secrets.choice(all_chars))
    
    # 打乱顺序
    secrets.SystemRandom().shuffle(password)
    
    return ''.join(password)


def generate_email_code() -> str:
    """生成6位数字验证码"""
    return ''.join([str(secrets.randbelow(10)) for _ in range(6)])


async def send_email_code_method(db: Session, email: EmailStr, user_id: uuid.UUID):
    """发送邮箱验证码"""
    business_logger.info(f"发送邮箱验证码: email={email}")

    # 检查发送间隔
    rate_limit_key = f"email_code_rate:{user_id}"
    last_send = await aio_redis_get(rate_limit_key)

    if last_send:
        raise BusinessException("请稍后再试，验证码发送间隔为1分钟", code=BizCode.RATE_LIMITED)

    # 检查新邮箱是否已被使用
    existing_user = user_repository.get_user_by_email(db=db, email=email)
    if existing_user and existing_user.id != user_id:
        raise BusinessException("邮箱已被使用", code=BizCode.USER_EMAIL_ALREADY_EXISTS)

    if existing_user and existing_user.id == user_id:
        raise BusinessException("新邮箱与当前邮箱相同", code=BizCode.DUPLICATE_NAME)

    # 生成验证码
    code = generate_email_code()

    # 存储到 Redis，5分钟过期
    cache_key = f"email_code:{user_id}:{email}"
    await aio_redis_set(cache_key, json.dumps(code), expire=300)

    # 发送邮件
    await send_email(
        email,
        "邮箱验证码",
        f'<p>您的验证码是：<strong>{code}</strong></p><p>验证码在5分钟内有效。</p>'
    )

    # 设置发送间隔限制，60秒
    await aio_redis_set(rate_limit_key, "1", expire=60)

    business_logger.info(f"邮箱验证码已发送: {email}")


async def verify_and_change_email(db: Session, user_id: uuid.UUID, new_email: EmailStr, code: str) -> User:
    """验证验证码并修改邮箱"""
    business_logger.info(f"验证并修改邮箱: user_id={user_id}, new_email={new_email}")

    db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)

    # 验证验证码
    cache_key = f"email_code:{user_id}:{new_email}"
    cached_code = await aio_redis_get(cache_key)

    if not cached_code:
        raise BusinessException("验证码已过期", code=BizCode.VALIDATION_FAILED)

    if json.loads(cached_code) != code:
        raise BusinessException("验证码错误", code=BizCode.VALIDATION_FAILED)

    # 修改邮箱
    db_user.email = new_email
    db.commit()
    db.refresh(db_user)

    # 删除验证码
    await aio_redis_delete(cache_key)

    # 使所有旧 tokens 失效
    # await SessionService.invalidate_all_user_tokens(str(user_id))

    business_logger.info(f"用户邮箱修改成功: {db_user.username}, new_email={new_email}")
    # 决策 #11 修订：用户状态变更发通知，identity 重建快照（快照失效分级：user 级）
    await notify_user_async(str(user_id))
    return db_user


# def generate_email_token(user_id: str, old_email: str, new_email: str) -> str:
#     """生成邮箱修改token"""
#     payload = {
#         "user_id": user_id,
#         "old_email": old_email,
#         "new_email": new_email,
#         "exp": datetime.datetime.now(datetime.timezone.utc) + timedelta(hours=24)
#     }
#     return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
#
#
# def verify_email_token(token: str) -> dict:
#     """验证邮箱修改token"""
#     try:
#         payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
#         return payload
#     except jwt.ExpiredSignatureError:
#         raise BusinessException("链接已过期", code=BizCode.VALIDATION_FAILED)
#     except jwt.InvalidTokenError:
#         raise BusinessException("无效的链接", code=BizCode.VALIDATION_FAILED)
#
#
# async def request_change_email(db: Session, user_id: uuid.UUID, new_email: EmailStr, current_user: User):
#     """请求修改邮箱，发送验证邮件"""
#     business_logger.info(f"用户请求修改邮箱: user_id={user_id}, new_email={new_email}")
#
#     if current_user.id != user_id:
#         raise PermissionDeniedException("只能修改自己的邮箱")
#
#     db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
#     if not db_user:
#         raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
#
#     if db_user.email == new_email:
#         raise BusinessException("新邮箱与当前邮箱相同", code=BizCode.VALIDATION_FAILED)
#
#     existing_user = user_repository.get_user_by_email(db=db, email=new_email)
#     if existing_user and existing_user.id != user_id:
#         raise BusinessException("邮箱已被使用", code=BizCode.DUPLICATE_NAME)
#
#     token = generate_email_token(str(user_id), db_user.email, new_email)
#
#     # 发送确认邮件到旧邮箱
#     old_email_link = f"{settings.BASE_URL}/api/users/email/confirm-email-change?token={token}"
#     await send_email(
#         db_user.email,
#         "确认修改邮箱",
#         f'<p>请点击以下链接确认修改邮箱：</p><a href="{old_email_link}">确认修改</a>'
#     )
#
#     business_logger.info(f"邮箱修改确认邮件已发送到旧邮箱: {db_user.email}")
#
#
# async def confirm_email_change(db: Session, token: str):
#     """确认修改邮箱（旧邮箱确认）"""
#     payload = verify_email_token(token)
#     user_id = uuid.UUID(payload["user_id"])
#     new_email = payload["new_email"]
#
#     db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
#     if not db_user:
#         raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
#
#     # 发送激活邮件到新邮箱
#     activate_link = f"{settings.BASE_URL}/api/users/email/activate-new-email?token={token}"
#     await send_email(
#         new_email,
#         "激活新邮箱",
#         f'<p>请点击以下链接激活新邮箱：</p><a href="{activate_link}">激活邮箱</a>'
#     )
#
#     business_logger.info(f"新邮箱激活邮件已发送: {new_email}")
#
#
# async def activate_new_email(db: Session, token: str) -> User:
#     """激活新邮箱"""
#     payload = verify_email_token(token)
#     user_id = uuid.UUID(payload["user_id"])
#     new_email = payload["new_email"]
#
#     db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
#     if not db_user:
#         raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
#
#     db_user.email = new_email
#     db.commit()
#     db.refresh(db_user)
#
#     # 使所有旧 tokens 失效
#     await SessionService.invalidate_all_user_tokens(str(user_id))
#
#     business_logger.info(f"用户邮箱修改成功: {db_user.username}, new_email={new_email}")
#     return db_user


def get_user_language_preference(db: Session, user_id: uuid.UUID, current_user: User) -> str:
    """获取用户语言偏好"""
    business_logger.info(f"获取用户语言偏好: user_id={user_id}")
    
    # 权限检查：只能获取自己的语言偏好
    if current_user.id != user_id:
        raise PermissionDeniedException("只能获取自己的语言偏好")
    
    db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
    
    language = db_user.preferred_language or "zh"
    business_logger.info(f"用户语言偏好: {db_user.username}, language={language}")
    return language


def update_user_language_preference(
    db: Session, 
    user_id: uuid.UUID, 
    language: str, 
    current_user: User
) -> User:
    """更新用户语言偏好"""
    business_logger.info(f"更新用户语言偏好: user_id={user_id}, language={language}")
    
    # 权限检查：只能修改自己的语言偏好
    if current_user.id != user_id:
        raise PermissionDeniedException("只能修改自己的语言偏好")
    
    # 验证语言代码是否支持
    from app.core.config import settings
    if language not in settings.I18N_SUPPORTED_LANGUAGES:
        raise BusinessException(
            f"不支持的语言代码: {language}。支持的语言: {', '.join(settings.I18N_SUPPORTED_LANGUAGES)}",
            code=BizCode.VALIDATION_FAILED
        )
    
    db_user = user_repository.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise BusinessException("用户不存在", code=BizCode.USER_NOT_FOUND)
    
    # 更新语言偏好
    db_user.preferred_language = language
    db.commit()
    db.refresh(db_user)
    
    business_logger.info(f"用户语言偏好更新成功: {db_user.username}, language={language}")
    return db_user
