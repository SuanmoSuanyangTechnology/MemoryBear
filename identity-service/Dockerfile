# MemoryBear identity-service 镜像
# 构建 context = core 仓库根（含 packages/、identity-service/ 等；企业版 compose
# 以 core/ 为 context，社区版以 core 独立仓库根为 context，同一 Dockerfile）：
#
#   docker build -f identity-service/Dockerfile \
#     -t <registry>/memorybear/identity-service:latest .
#   海外构建加 --build-arg NEED_MIRROR=0

FROM python:3.12-slim

ARG NEED_MIRROR=1

# 零 apt：asyncpg/pydantic-core 等均有 cp312 manylinux wheel，无需编译期系统依赖
# pip 走清华镜像（NEED_MIRROR=1 时）
RUN if [ "$NEED_MIRROR" = "1" ]; then \
        pip3 config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple && \
        pip3 config set global.trusted-host pypi.tuna.tsinghua.edu.cn; \
    fi

# auth-sdk / error-core 先于目标服务安装：identity pyproject 的 [tool.uv.sources]
# 仅 uv 识别，pip 构建需 path 依赖已满足（均不在 PyPI，path 安装为唯一来源）
# alembic.ini + migrations 一并拷入（prepend_sys_path=src），供 pod 内执行迁移
COPY packages/auth-sdk /app/packages/auth-sdk
COPY packages/error-core /app/packages/error-core
COPY packages/redbear-model /app/packages/redbear-model
COPY packages/observability-core /app/packages/observability-core
COPY packages/permission-core /app/packages/permission-core
# migrations 单独 COPY：多源 COPY 到以 / 结尾的目标会平铺目录内容，
# 而 alembic.ini 的 script_location = migrations 需要 migrations/ 子目录
COPY identity-service/pyproject.toml identity-service/alembic.ini /app/identity-service/
COPY identity-service/migrations /app/identity-service/migrations
COPY identity-service/src /app/identity-service/src
WORKDIR /app/identity-service
RUN pip install --no-cache-dir -e /app/packages/auth-sdk && pip install --no-cache-dir -e /app/packages/error-core && pip install --no-cache-dir -e /app/packages/redbear-model && pip install --no-cache-dir -e /app/packages/observability-core && pip install --no-cache-dir -e /app/packages/permission-core && pip install --no-cache-dir .

EXPOSE 8001

# exec 前缀：替换 shell 成为 PID 1，K8s 优雅终止（SIGTERM）直达 uvicorn
CMD exec uvicorn src.main:app --host 0.0.0.0 --port 8001
