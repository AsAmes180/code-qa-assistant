FROM python:3.12-slim

# 国内/内网构建可覆盖 Debian apt 源（默认官方源 deb.debian.org，直连常 502/限速）。
# python:3.12-slim 基于 Debian 13 (trixie)，apt 源为 deb822 格式的
# /etc/apt/sources.list.d/debian.sources；把「host/路径」整体替换即可同时覆盖
# 主源与 security 源（值不带协议，构建时统一以 https 输出）：
#   docker compose build --build-arg APT_MIRROR=mirrors.aliyun.com/debian backend
ARG APT_MIRROR=""

RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|http://deb.debian.org/debian|https://$APT_MIRROR|g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi && apt-get update && apt-get install -y --no-install-recommends \
    git openssh-client ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 国内/内网构建可覆盖源（默认官方 PyPI）：
#   docker compose build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple backend
ARG PIP_INDEX_URL=https://pypi.org/simple

COPY requirements.txt .
# --timeout/--retries：外网构建环境直连 pypi 偶发读超时，加大容错
RUN pip install --no-cache-dir --timeout 120 --retries 5 \
    --index-url "$PIP_INDEX_URL" -r requirements.txt

COPY app ./app
# 运维脚本随镜像分发：README 里的「容器内重置管理员口令 / 生成密钥」
# 直接 `docker compose exec backend python scripts/xxx.py`，不 COPY 会 404。
COPY scripts ./scripts
# Alembic 迁移脚本随镜像分发：启动时自动纳管数据库（空库 upgrade 建表 / 老库 stamp 版本号）。
# 已纳管的库升级需显式执行 `alembic upgrade head`（见 README「升级已有部署」）。
COPY alembic.ini ./
COPY migrations ./migrations

RUN useradd -m runner && mkdir -p /app/data && chown -R runner:runner /app
USER runner

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
