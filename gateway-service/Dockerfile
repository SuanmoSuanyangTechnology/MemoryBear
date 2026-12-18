# MemoryBear gateway-service 镜像
# 构建 context = core 仓库根（含 packages/、gateway-service/ 等；企业版 compose
# 以 core/ 为 context，社区版以 core 独立仓库根为 context，同一 Dockerfile）：
#
#   docker build -f gateway-service/Dockerfile \
#     -t <registry>/memorybear/gateway-service:latest .
#   海外构建加 --build-arg NEED_MIRROR=0

FROM python:3.12-slim

ARG NEED_MIRROR=1

# 零 apt：asyncpg/psycopg2-binary/pydantic-core 等均有 cp312 manylinux wheel，
# psycopg2-binary 静态捆绑 libpq，无需编译期系统依赖
# pip 走清华镜像（NEED_MIRROR=1 时）
RUN if [ "$NEED_MIRROR" = "1" ]; then \
        pip3 config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple && \
        pip3 config set global.trusted-host pypi.tuna.tsinghua.edu.cn; \
    fi

# memorybear-grpc is installed before the service for the same reason as
# auth-sdk: path sources in [tool.uv.sources] are uv-only, and pip needs the
# package satisfied first (it is not on PyPI).
COPY packages/auth-sdk /app/packages/auth-sdk
COPY packages/error-core /app/packages/error-core
COPY packages/memorybear-grpc /app/packages/memorybear-grpc
COPY packages/observability-core /app/packages/observability-core
COPY gateway-service/pyproject.toml /app/gateway-service/
COPY gateway-service/src /app/gateway-service/src
# 路由表默认文件内置进镜像（固定路径 /etc/gateway/routes.json）：裸部署开箱即用；
# compose/k8s 以 bind-mount / ConfigMap 挂载同一路径覆盖镜像默认
COPY gateway-service/routes.json /etc/gateway/routes.json
WORKDIR /app/gateway-service
RUN pip install --no-cache-dir \
      -e /app/packages/auth-sdk \
      -e /app/packages/error-core \
      -e /app/packages/memorybear-grpc \
      -e /app/packages/observability-core && \
    pip install --no-cache-dir .

EXPOSE 8002

# exec 前缀：替换 shell 成为 PID 1，K8s 优雅终止（SIGTERM）直达 uvicorn
CMD exec uvicorn src.main:app --host 0.0.0.0 --port 8002 --loop asyncio
