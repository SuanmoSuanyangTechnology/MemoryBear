"""网关服务配置。

Redis 连接复用老单体 .env 的原始变量命名（REDIS_HOST/REDIS_PORT/REDIS_DB）；
用户 JWT 验签参数与老单体一致（SECRET_KEY/HS256）；内部 token 签发的密钥与
TTL 为网关特有配置（决策 #5：本地 RS256 签发，KMS 就绪后切远程签发）。
"""
import json
import os
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()

# 镜像内置默认路由文件（Dockerfile COPY 的固定路径）：裸部署未显式配置时兜底；
# compose/k8s 以 bind-mount / ConfigMap 挂载同一路径覆盖镜像默认
_DEFAULT_ROUTES_FILE = "/etc/gateway/routes.json"


def _read_routes_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"TARGET_ROUTES_FILE unreadable/invalid: {path}: {exc}") from exc


def active_routes_file() -> str | None:
    """The file the current route source reads, or None when env/empty wins.

    Only a file-backed source takes part in hot reload; TARGET_ROUTES env is
    static for the process lifetime.
    """

    path = os.getenv("TARGET_ROUTES_FILE")
    if path:
        return path
    if os.getenv("TARGET_ROUTES"):
        return None
    if os.path.exists(_DEFAULT_ROUTES_FILE):
        return _DEFAULT_ROUTES_FILE
    return None


def read_target_routes_file(path: str) -> list:
    """Read and validate one route file; raises instead of falling back."""

    from src.forward import TargetRoute  # 延迟导入避免循环

    raw = _read_routes_file(path)
    return [TargetRoute(**item) for item in raw.get("routes", [])]


def _target_routes_raw() -> dict:
    path = os.getenv("TARGET_ROUTES_FILE")
    if path:
        # 显式配置：文件缺失/非法 = misconfiguration → 启动失败（fail-fast）
        return _read_routes_file(path)
    env = os.getenv("TARGET_ROUTES")
    if env:
        return json.loads(env)
    if os.path.exists(_DEFAULT_ROUTES_FILE):
        return _read_routes_file(_DEFAULT_ROUTES_FILE)
    return {}


class Settings:
    # ---- Redis（用户快照 + 审计队列）----
    REDIS_HOST: str = os.getenv("REDIS_HOST", "127.0.0.1")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_DB: int = int(os.getenv("REDIS_DB", "0"))
    REDIS_PASSWORD: str | None = os.getenv("REDIS_PASSWORD") or None
    REDIS_URL: str = (
        f"redis://:{quote_plus(REDIS_PASSWORD)}@{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
        if REDIS_PASSWORD
        else f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
    )
    # 微服务新增：Redis 单命令超时（ms）——快照读取 fail-closed 的判定窗口
    REDIS_CMD_TIMEOUT_MS: int = int(os.getenv("REDIS_CMD_TIMEOUT_MS", "500"))

    # ---- Redis 连接池显式化（默认值与 redis-py 一致，防静默漂移/可观测/可调）----
    # 惰性读 env（理由同 auth_strategy_name）。注意多 worker/多副本时按进程计，
    # 总量 = REDIS_MAX_CONNECTIONS × worker 数，须与 Redis maxclients 对齐。
    @property
    def redis_max_connections(self) -> int:
        value = int(os.getenv("REDIS_MAX_CONNECTIONS", "100"))
        if value <= 0:
            raise RuntimeError("REDIS_MAX_CONNECTIONS must be > 0")
        return value

    # 空闲超过该秒数的连接在下次使用前 PING 自检，死连接重建而非命令直接失败；
    # 0 = 关闭健康检查（redis-py 默认）
    @property
    def redis_health_check_interval_s(self) -> int:
        value = int(os.getenv("REDIS_HEALTH_CHECK_INTERVAL_S", "30"))
        if value < 0:
            raise RuntimeError("REDIS_HEALTH_CHECK_INTERVAL_S must be >= 0")
        return value

    # 连接名：CLIENT LIST / CLIENT INFO 可直接按 Pod 归因。容器内 HOSTNAME = pod 名
    @property
    def redis_client_name(self) -> str:
        return (os.getenv("REDIS_CLIENT_NAME", "").strip()
                or f"gateway-{os.getenv('HOSTNAME', 'local')}")

    # ---- 用户 JWT 验签（与老单体 security.py 一致；TokenVerifier 按 header alg
    # 自适应 HS256/RS256，网关未配 JWKS → 实际仅 HS256 可走通，fail-closed）----
    # 无默认：缺失时验签必然失败，fail-closed
    SECRET_KEY: str = os.getenv("SECRET_KEY")

    # ---- 内部 token 签发（决策 #5：本地 RS256；KMS 降级：环境变量/挂载注入私钥）----
    INTERNAL_ISSUER_PRIVATE_KEY: str = os.getenv("INTERNAL_ISSUER_PRIVATE_KEY")
    INTERNAL_ISSUER_KID: str = os.getenv("INTERNAL_ISSUER_KID", "internal-1")
    INTERNAL_TOKEN_TTL: int = int(os.getenv("INTERNAL_TOKEN_TTL", "120"))
    INTERNAL_TOKEN_LEEWAY: int = int(os.getenv("INTERNAL_TOKEN_LEEWAY", "30"))

    # ---- 服务自身配置 ----
    SERVICE_NAME: str = "gateway"
    # /stub 与 /v1/stub 回显注入的身份头与内部 token，仅供 e2e/单测；生产必须关闭
    ENABLE_STUB_ENDPOINTS: bool = (
        os.getenv("ENABLE_STUB_ENDPOINTS", "false").lower() == "true"
    )
    # Audit stream (identity consumes it via XREADGROUP and persists events).
    # An explicit key wins; otherwise derive audit:stream:<DB_NAME>, which must
    # match identity's write-side name. Gateway connects to no database: DB_NAME
    # is only the shared deployment namespace.
    AUDIT_STREAM_KEY: str = os.getenv("AUDIT_STREAM_KEY", "").strip()
    # Hard cap on stream length (approximate trim): bounds Redis memory when
    # the identity consumer lags; long-term retention is audit_logs.
    AUDIT_STREAM_MAXLEN: int = int(os.getenv("AUDIT_STREAM_MAXLEN", "500000"))
    DB_NAME: str = os.getenv("DB_NAME", "").strip()
    # 凭据类型判定路径前缀（设计 §3.2）：命中前缀 → API key 路径，其余 → 用户 JWT 路径
    API_KEY_PATH_PREFIXES: tuple[str, ...] = tuple(
        p for p in os.getenv("API_KEY_PATH_PREFIXES", "/v1/").split(",") if p)

    # ---- API key 快照回源（identity 是凭据权威；空 URL = 关闭回源，miss 即 401）----
    IDENTITY_API_KEY_VERIFY_URL: str = os.getenv("IDENTITY_API_KEY_VERIFY_URL", "").strip()
    IDENTITY_API_KEY_VERIFY_TIMEOUT_MS: int = int(
        os.getenv("IDENTITY_API_KEY_VERIFY_TIMEOUT_MS", "1500"))
    # 负缓存 TTL：identity 明确 401 后短期不再回源；0 = 关闭负缓存
    API_KEY_MISS_CACHE_TTL_SECONDS: int = int(
        os.getenv("API_KEY_MISS_CACHE_TTL_SECONDS", "30"))
    # ---- 用户快照回源（决策 C，2026-12-08：Redis 故障时以 identity DB 为准恢复可用性）----
    # 基础 URL，不含 user_id（形如 http://identity-service:8001/internal/user-snapshot）；
    # 空 URL = 关闭回源（不可用 → 503）
    IDENTITY_USER_SNAPSHOT_URL: str = os.getenv(
        "IDENTITY_USER_SNAPSHOT_URL", "").strip()
    IDENTITY_USER_SNAPSHOT_TIMEOUT_MS: int = int(
        os.getenv("IDENTITY_USER_SNAPSHOT_TIMEOUT_MS", "1500"))
    # 回源并发上限：Redis 整体故障时全体用户同时 miss，防止打垮 identity/DB
    IDENTITY_USER_SNAPSHOT_MAX_CONCURRENT: int = int(
        os.getenv("IDENTITY_USER_SNAPSHOT_MAX_CONCURRENT", "64"))

    @property
    def identity_backfill_cooldown_s(self) -> float:
        """Backfill failure cooldown, lazily read (same rationale as the other
        env-backed switches). While identity/DB are unavailable it stops each
        miss from re-paying the full backfill timeout, which would turn a short
        outage into a whole batch of multi-second 503s. Default 5s: covers one
        worst-case backfill budget while staying inside the client retry window.
        0 = disabled."""
        value = float(os.getenv("IDENTITY_BACKFILL_COOLDOWN_S", "5").strip() or "5")
        if value < 0:
            raise RuntimeError("IDENTITY_BACKFILL_COOLDOWN_S must be >= 0")
        return value

    @property
    def audit_stream_key_name(self) -> str:
        """Resolve the deployment-scoped audit stream key (fail-fast).

        Never falls back to the legacy shared ``audit:stream``: identity no
        longer consumes that key, so silently writing there would drop audit
        events while both sides look healthy.
        """

        if self.AUDIT_STREAM_KEY:
            return self.AUDIT_STREAM_KEY
        if not self.DB_NAME:
            raise RuntimeError(
                "AUDIT_STREAM_KEY or DB_NAME is required to scope the audit stream"
            )
        return f"audit:stream:{self.DB_NAME}"

    # ---- 鉴权策略（direct 内置社区版 / gateway 企业插件）----
    # 惰性读 env（理由同 TARGET_ROUTES：类体 env 在 import 时冻结，property
    # 保证部署/测试运行期按环境切换生效）
    @property
    def auth_strategy_name(self) -> str:
        return os.getenv("AUTH_STRATEGY", "direct")

    # ---- 用户路径固定窗口限流（评审稿 4.2.2）----
    # 惰性读 env：类体 env 在 import 时冻结，property 支持部署/测试运行期按环境切换
    @property
    def user_rate_limit_per_minute(self) -> int:
        return int(os.getenv("USER_RATE_LIMIT_PER_MINUTE", "600"))

    # ---- API key 限流降级（决策 C，2026-12-08）----
    # closed（默认）：配额状态不可得 → 503 可重试；open：放行（关闭强制，回滚杠杆）
    @property
    def rate_limit_fail_mode(self) -> str:
        value = os.getenv("RATE_LIMIT_FAIL_MODE", "closed").strip().lower()
        if value not in ("closed", "open"):
            raise RuntimeError("RATE_LIMIT_FAIL_MODE must be 'closed' or 'open'")
        return value

    # ---- 转发目标路由（文件/env 三层，惰性读）----
    # 优先级：TARGET_ROUTES_FILE（部署显式指向，缺失/非法 = misconfiguration →
    # RuntimeError 启动失败）> TARGET_ROUTES env（旧行为）> 镜像内置默认
    # /etc/gateway/routes.json（Dockerfile COPY，裸部署开箱即用；存在即读）> 空路由。
    # compose bind-mount / K8s ConfigMap 挂载同路径覆盖镜像默认；新增服务只改
    # 路由文件不动代码。文件源由 RouteFileWatcher 每 5 秒轮询热加载。
    @property
    def target_routes(self) -> list:
        from src.forward import TargetRoute  # 延迟导入避免循环
        raw = _target_routes_raw()
        return [TargetRoute(**item) for item in raw.get("routes", [])]

    @property
    def route_reload_interval_s(self) -> float:
        value = float(os.getenv("GATEWAY_ROUTE_RELOAD_INTERVAL_S", "5"))
        if value <= 0:
            raise RuntimeError("GATEWAY_ROUTE_RELOAD_INTERVAL_S must be > 0")
        return value

    # ---- East-west gRPC (gateway -> application chat) ----
    # Lazy reads for the same reason as target_routes: deployment and tests
    # switch them at runtime.
    @property
    def app_chat_protocol(self) -> str:
        """Default protocol for routes that do not declare one explicitly."""

        value = os.getenv("GATEWAY_APP_CHAT_PROTOCOL", "").strip().lower()
        if value not in ("", "http", "grpc"):
            raise RuntimeError(
                "GATEWAY_APP_CHAT_PROTOCOL must be one of: '' (route default), http, grpc"
            )
        return value

    @property
    def application_service_grpc_target(self) -> str:
        # One headless Service per workload (`clusterIP: None`) exposes both
        # 8080/http and 9090/grpc, so round_robin resolves per-Pod IPs under the
        # unchanged service name instead of pinning to one VIP connection.
        return os.getenv(
            "APPLICATION_SERVICE_GRPC_TARGET",
            "dns:///application-service:9090",
        )

    @property
    def gateway_grpc_deadline_s(self) -> float:
        return float(os.getenv("GATEWAY_GRPC_DEADLINE_S", "3600"))

    @property
    def grpc_max_message_bytes(self) -> int:
        return int(os.getenv("GRPC_MAX_MESSAGE_BYTES", "67108864"))

    @property
    def grpc_keepalive_time_ms(self) -> int:
        return int(os.getenv("GRPC_KEEPALIVE_TIME_MS", "30000"))

    @property
    def grpc_keepalive_timeout_ms(self) -> int:
        return int(os.getenv("GRPC_KEEPALIVE_TIMEOUT_MS", "10000"))

    @property
    def grpc_shutdown_grace_s(self) -> float:
        return float(os.getenv("GRPC_SHUTDOWN_GRACE_S", "20"))

    @property
    def gateway_stream_max_connections(self) -> int:
        return int(os.getenv("GATEWAY_STREAM_MAX_CONNECTIONS", "100"))

    @property
    def gateway_stream_heartbeat_s(self) -> float:
        return float(os.getenv("GATEWAY_STREAM_HEARTBEAT_S", "30"))

    @property
    def gateway_stream_idle_timeout_s(self) -> float:
        return float(os.getenv("GATEWAY_STREAM_IDLE_TIMEOUT_S", "300"))

    # ---- 统一日志（设计 §6）----
    @property
    def gateway_log_level(self) -> str:
        return os.getenv("GATEWAY_LOG_LEVEL", "INFO").strip() or "INFO"

    @property
    def gateway_log_format(self) -> str:
        return os.getenv("GATEWAY_LOG_FORMAT", "text").strip() or "text"

    # ---- Enterprise middlewares (CORS at the edge, License before auth) ----
    @property
    def enterprise_middlewares_enabled(self) -> bool:
        return os.getenv(
            "GATEWAY_ENTERPRISE_MIDDLEWARES", "true").lower() == "true"

    @property
    def cors_static_origins(self) -> tuple[str, ...]:
        raw = [os.getenv("WEB_URL", "").strip()]
        raw.extend(o.strip() for o in os.getenv("CORS_ORIGINS", "").split(","))
        seen: dict[str, None] = {}
        for origin in raw:
            if origin:
                seen.setdefault(origin, None)
        return tuple(seen)

    @property
    def cors_snapshot_key(self) -> str:
        return os.getenv("CORS_SNAPSHOT_KEY", "cors:origins")

    @property
    def cors_cache_ttl_s(self) -> float:
        return float(os.getenv("CORS_CACHE_TTL_S", "60"))


settings = Settings()
